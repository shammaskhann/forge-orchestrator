import os
import subprocess
import sys
from pathlib import Path

import pytest

from forge.integrations.contract import IntegrationFailure
from forge.integrations.repository import (
    RepositoryError,
    UnsafePath,
    WorktreeManager,
    clone,
    inspect,
    safe_path,
)
from forge.workspace import git


def make_repo(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "t")
    git(path, "config", "user.email", "t@localhost")
    git(path, "config", "core.autocrlf", "false")
    (path / "app.py").write_text("one\n", newline="\n")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "first")
    return path


def junction(link: Path, target: Path) -> None:
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path / "repo")


@pytest.fixture
def manager(repo, tmp_path):
    return WorktreeManager(repo, tmp_path / "trees")


def test_inspect(repo, tmp_path):
    git(repo, "remote", "add", "origin", "https://user:hunter2pass@example.com/a/b.git?token=abc")
    (repo / "forge.yaml").write_text("name: x\nchecks:\n- name: test\n  command: [python, -V]\n")
    info = inspect(repo)
    assert info.branch == "main" and info.head and not info.clean and info.changed_files == 1
    assert info.remotes == {"origin": "https://example.com/a/b.git"}
    assert info.check_commands == {"test": ["python", "-V"]}
    assert [c.subject for c in info.recent_commits] == ["first"]
    assert ".env" in info.protected_paths and len(info.worktrees) == 1
    (repo / "sub").mkdir()
    for wrong in (repo / "sub", tmp_path):
        with pytest.raises(RepositoryError):
            inspect(wrong)


@pytest.mark.parametrize(
    "bad",
    [
        "", "/etc/passwd", "\\windows", "C:/x", "c:x", "../x", "a/../../x", "\\\\server\\share\\x",
        "//server/x", "app.py:stream", "app.py::$DATA", "NUL", "a/con.txt", "COM1", "aux .log", "a.", "a ",
        "dir./x", "PROGRA~1/x", "GIT~1/config", ".git/config", "a/.GIT/x", "a*b", "a\0b",
    ],
)  # fmt: skip
def test_safe_path_refuses(tmp_path, bad):
    with pytest.raises(UnsafePath):
        safe_path(tmp_path, bad)


def test_safe_path_accepts(tmp_path):
    assert safe_path(tmp_path, "./src\\a b/.env.example") == tmp_path.resolve() / "src/a b/.env.example"
    assert safe_path(tmp_path, ".gitignore").name == ".gitignore"


@pytest.mark.skipif(os.name != "nt", reason="junctions")
def test_safe_path_junctions(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    (root / ".git").mkdir(parents=True)
    outside.mkdir()
    junction(root / "out", outside)
    junction(root / "inner", root / ".git")
    for bad in ("out", "out/new.txt", "inner/config"):
        with pytest.raises(UnsafePath):
            safe_path(root, bad)


def test_clone(repo, tmp_path):
    parent = tmp_path / "clones"
    parent.mkdir()
    hook = repo / ".git/hooks/post-checkout"
    hook.write_text("#!/bin/sh\ntouch hooked\n", newline="\n")
    target = clone(str(repo), parent, "copy")
    assert (target / "app.py").is_file() and not (target / "hooked").exists()
    with pytest.raises(RepositoryError, match="already exists"):
        clone(str(repo), parent, "copy")
    for url in ("ext::sh -c x", "file:///c:/x", "--upload-pack=x", "http://example.com/x", "relative/dir"):
        with pytest.raises(RepositoryError):
            clone(url, parent, "new")
    for name in ("-x", "..", "a/b", "NUL"):
        with pytest.raises(RepositoryError):
            clone(str(repo), parent, name)
    with pytest.raises(IntegrationFailure):
        clone("https://127.0.0.1/x.git", parent, "new")
    assert sorted(p.name for p in parent.iterdir()) == ["copy"]


def test_worktrees_are_isolated(repo, manager):
    a, b = manager.create("a"), manager.create("b")
    assert a.path != b.path and a.branch != b.branch and a.state == "clean" and a.can_clean_up
    (Path(a.path) / "app.py").write_text("from a\n")
    assert (Path(b.path) / "app.py").read_text() == "one\n" == (repo / "app.py").read_text()
    states = {w.task: (w.state, w.changed_files, w.can_clean_up) for w in manager.list()}
    assert states == {"a": ("dirty", 1, False), "b": ("clean", 0, True)}
    for key in ("a", "A", "../x", "-x", "nul"):
        with pytest.raises(RepositoryError):
            manager.create(key)
    git(repo, "branch", "forge/wt-taken")
    with pytest.raises(RepositoryError, match="branch"):
        manager.create("taken")


def test_concurrent_create(repo, tmp_path):
    script = (
        "import sys; from forge.integrations.repository import WorktreeManager as M\n"
        "try: M(sys.argv[1], sys.argv[2]).create('same'); print('made')\n"
        "except Exception as e: print('refused', e)\n"
    )
    argv = [sys.executable, "-c", script, str(repo), str(tmp_path / "trees")]
    children = [subprocess.Popen(argv, stdout=subprocess.PIPE, text=True) for _ in range(2)]
    said = sorted(c.communicate(timeout=60)[0].split()[0] for c in children)
    assert said == ["made", "refused"]


def test_cleanup_needs_a_current_patch(repo, manager, tmp_path):
    tree = Path(manager.create("a").path)
    (tree / "app.py").write_bytes(b"changed\r\n")
    (tree / "new.txt").write_text("new\n")
    with pytest.raises(RepositoryError, match="uncommitted"):
        manager.cleanup("a")
    with pytest.raises(RepositoryError, match="patch first"):
        manager.cleanup("a", force=True)
    patch = tmp_path / "a.patch"
    with pytest.raises(RepositoryError, match="outside"):
        manager.capture_patch("a", tree / "p.patch")
    assert manager.capture_patch("a", patch)
    with pytest.raises(RepositoryError, match="uncommitted"):
        manager.cleanup("a")
    (tree / "later.txt").write_text("after the patch\n")
    with pytest.raises(RepositoryError, match="older"):
        manager.cleanup("a", force=True)
    (tree / "later.txt").unlink()
    manager.capture_patch("a", patch)
    manager.cleanup("a", force=True)
    assert not tree.exists() and not manager.list()
    assert not git(repo, "branch", "--list", "forge/wt-a").strip()
    git(repo, "apply", str(patch))
    assert (repo / "app.py").read_bytes() == b"changed\r\n" and (repo / "new.txt").is_file()


def test_commit_diff_and_merge(repo, manager):
    tree = Path(manager.create("a").path)
    (tree / "app.py").write_text("two\n")
    (tree / "other.txt").write_text("x\n")
    (tree / ".env").write_text("API_KEY=abc123def456\n")
    assert "+two" in manager.diff("a") and "abc123" not in manager.diff("a")
    with pytest.raises(RepositoryError, match="secret"):
        manager.prepare_commit("a", "all")
    with pytest.raises(RepositoryError, match="not changed"):
        manager.prepare_commit("a", "m", ["nothing.txt"])
    manager.prepare_commit("a", "-m is only text", ["app.py"])
    (tree / ".env").unlink()
    assert manager.status("a").changed_files == 1
    manager.prepare_commit("a", "rest")
    info = manager.status("a")
    assert (info.state, info.unmerged_commits) == ("committed", 2)
    with pytest.raises(RepositoryError, match="unmerged"):
        manager.cleanup("a")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge", info.branch)
    assert manager.status("a").state == "merged"
    manager.cleanup("a")
    assert not tree.exists()


@pytest.mark.skipif(os.name != "nt", reason="junctions")
def test_cleanup_does_not_delete_through_a_junction(manager, tmp_path):
    outside = tmp_path / "keep"
    outside.mkdir()
    (outside / "precious.txt").write_text("x")
    tree = Path(manager.create("a").path)
    junction(tree / "link", outside)
    manager.capture_patch("a", tmp_path / "a.patch")
    manager.cleanup("a", force=True)
    assert not tree.exists() and (outside / "precious.txt").is_file()
