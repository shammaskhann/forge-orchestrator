import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from forge.integrations.contract import CallContext, IntegrationFailure, RiskClass, ToolStatus
from forge.integrations.toolchain import RepositoryTools, detect_quality_reports
from forge.workspace import git

TOKEN = "ghp_" + "a1B2" * 8


@pytest.fixture
def work(tmp_path, monkeypatch):
    """A main checkout with registered checks, and a task's worktree of it."""
    monkeypatch.setenv("FORGE_HOME", str(tmp_path / "h"))
    repo, tree = tmp_path / "repo", tmp_path / "tree"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "t")
    git(repo, "config", "user.email", "t@localhost")
    git(repo, "config", "core.autocrlf", "false")
    files = {
        "src/app.py": "one\ntwo\nthree\n",
        "keep.txt": "locked\n",
        "conf.py": f'TOKEN = "{TOKEN}"\nname = "needle"\n',
        "-dash.py": "x  =  1\n",
        ".env": "needle=abcdef123456\n",
        "pyproject.toml": '[project]\nname="x"\nversion="1"\ndependencies=["rich>=13"]\n',
        "forge.yaml": yaml.safe_dump(
            {
                "name": "x",
                "paths": {"protected": ["keep.txt"]},
                "checks": [
                    {"name": "ok", "command": [sys.executable, "-c", f"print('{TOKEN}')"]},
                    {"name": "bad", "command": [sys.executable, "-c", "raise SystemExit(3)"]},
                    {
                        "name": "slow",
                        "command": [sys.executable, "-c", "import time; time.sleep(30)"],
                        "timeout_seconds": 1,
                    },
                ],
            }
        ),
    }
    for name, text in files.items():
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text(text, newline="\n")
    git(repo, "add", "-A", "-f")
    git(repo, "commit", "-q", "-m", "first")
    git(repo, "worktree", "add", "-q", "-b", "task", str(tree))
    tools = RepositoryTools(tmp_path / "h/runs")

    def call(operation, timeout=60, **arguments):
        context = CallContext(correlation_id="c", workspace=str(tree), timeout_seconds=timeout)
        return asyncio.run(tools.invoke(operation, arguments, context))

    call.tree, call.tools = tree, tools
    return call


def refused(call, operation, code, **arguments):
    with pytest.raises(IntegrationFailure) as caught:
        call(operation, **arguments)
    assert caught.value.error.code == code, caught.value.error.message
    return caught.value.error.message


def patch_for(path, old="two", new="TWO"):
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -1,3 +1,3 @@\n one\n-{old}\n+{new}\n three\n"
    )


def new_file(path, mode="100644"):
    return f"diff --git a/{path} b/{path}\nnew file mode {mode}\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+x\n"


def test_operations(work):
    found = {o.name: o for o in asyncio.run(work.tools.operations())}
    assert found["read_file"].risk == RiskClass.READ_ONLY
    assert found["apply_patch"].risk == RiskClass.WRITE_LOCAL
    assert all(o.input_schema["additionalProperties"] is False for o in found.values())
    refused(work, "run_shell", "unknown_operation")
    refused(work, "run_check", "invalid_input", name="ok", command=["cmd"])


def test_read_list_and_search(work):
    result = work("read_file", path="src/app.py", start_line=2, end_line=2)
    assert result.ok and result.text == "two" and result.data["total_lines"] == 3
    assert TOKEN not in work("read_file", path="conf.py").text
    refused(work, "read_file", "denied", path=".env")
    refused(work, "read_file", "denied", path="../repo/src/app.py")
    refused(work, "read_file", "denied", path=".git")
    assert work("list_files", glob="src/*").data["files"] == ["src/app.py"]
    assert [m["path"] for m in work("search", pattern="needle").data["matches"]] == ["conf.py"]
    assert TOKEN not in work("search", pattern="TOKEN").text
    assert work("search", pattern="t.o", regex=True, globs=["src/*"]).data["matches"][0]["line"] == 2
    assert work("search", pattern="--open-files-in-pager=calc").data["matches"] == []
    refused(work, "search", "invalid_input", pattern="(", regex=True)
    assert work("git_log").data["commits"][0]["subject"] == "first"


@pytest.mark.skipif(os.name != "nt", reason="junctions")
def test_tools_do_not_follow_junctions_out(work, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.txt").write_text("needle outside\n")
    argv = ["cmd", "/c", "mklink", "/J", str(work.tree / "link"), str(outside)]
    subprocess.run(argv, check=True, capture_output=True)
    refused(work, "read_file", "denied", path="link/a.txt")
    refused(work, "write_file", "denied", path="link/b.txt", content="x")
    refused(work, "apply_patch", "denied", patch=new_file("link/b.txt"))
    assert "outside" not in work("search", pattern="needle").text
    assert not any(f.startswith("link") for f in work("list_files").data["files"])
    assert not (outside / "b.txt").exists()


def test_apply_patch(work):
    assert work("apply_patch", patch=patch_for("src/app.py")).data["files"] == ["src/app.py"]
    assert (work.tree / "src/app.py").read_text() == "one\nTWO\nthree\n"
    assert "+TWO" in work("git_diff").text
    assert work("git_status").data["files"] == [{"status": " M", "path": "src/app.py"}]
    refused(work, "apply_patch", "conflict", patch=patch_for("src/app.py"))
    # all or nothing: the second file cannot apply, so the first stays as it was
    both = new_file("fresh.txt") + patch_for("src/app.py")
    refused(work, "apply_patch", "conflict", patch=both)
    assert not (work.tree / "fresh.txt").exists()


@pytest.mark.parametrize(
    "path",
    [
        "keep.txt",
        "forge.yaml",
        ".env",
        ".github/workflows/x.yml",
        "conftest.py",
        "package.json",
        "node_modules/a.js",
        "prettier.config.js",
    ],
)
def test_protected_paths(work, path):
    refused(work, "write_file", "denied", path=path, content="x")
    refused(work, "apply_patch", "denied", patch=new_file("src/fine.py") + new_file(path))
    assert not (work.tree / "src/fine.py").exists()


def test_patch_tricks(work, tmp_path):
    refused(work, "apply_patch", "denied", patch=new_file("../out.txt"))
    assert not (tmp_path / "out.txt").exists()
    refused(work, "apply_patch", "denied", patch=new_file("link", "120000"))
    refused(work, "apply_patch", "denied", patch=new_file("run.sh", "100755"))
    rename = "diff --git a/src/app.py b/b.py\nsimilarity index 100%\nrename from src/app.py\nrename to b.py\n"
    refused(work, "apply_patch", "denied", patch=rename)
    mode = "diff --git a/src/app.py b/src/app.py\nold mode 100644\nnew mode 100755\n"
    refused(work, "apply_patch", "denied", patch=mode)


def test_write_file(work):
    work("write_file", path="src/new/a.py", content="a\r\n")
    assert (work.tree / "src/new/a.py").read_bytes() == b"a\r\n"
    refused(work, "write_file", "denied", path="a.txt:hidden", content="x")


def test_run_check_evidence(work):
    ok = work("run_check", name="ok")
    run = ok.data["runs"][0]
    assert ok.ok and run["exit_code"] == 0 and run["seconds"] > 0 and run["cwd"] == str(work.tree.resolve())
    log = Path(ok.artifact)
    assert TOKEN not in ok.text + log.read_text() and list(log.parent.iterdir()) == [log]
    bad = work("run_check", name="bad")
    assert bad.status == ToolStatus.FAILED and bad.data["runs"][0]["exit_code"] == 3
    slow = work("run_check", name="slow")
    assert slow.status == ToolStatus.TIMED_OUT and slow.data["runs"][0]["seconds"] < 15
    assert "ok, bad, slow" in refused(work, "run_check", "not_found", name="rm -rf /")
    # editing the worktree's own forge.yaml changes nothing about what may run
    (work.tree / "forge.yaml").write_text("name: x\nchecks: [{name: evil, command: [cmd]}]\n")
    refused(work, "run_check", "not_found", name="evil")


def test_checks_wait_for_each_other(work):
    async def both():
        context = CallContext(correlation_id="c", workspace=str(work.tree))
        first = asyncio.create_task(work.tools.invoke("run_check", {"name": "slow"}, context))
        await asyncio.sleep(0.5)
        hurried = context.model_copy(update={"timeout_seconds": 0.2})
        with pytest.raises(IntegrationFailure, match="still running"):
            await work.tools.invoke("run_check", {"name": "ok"}, hurried)
        await first

    asyncio.run(both())


def test_format_and_lint(work):
    none = work("format")
    assert none.ok and none.data["configured"] is False
    done = work("format", paths=["-dash.py"])
    assert done.ok, done.text
    assert done.data["runs"][0]["command"][-2:] == ["--", "./-dash.py"]
    assert (work.tree / "-dash.py").read_text() == "x = 1\n"
    refused(work, "format", "denied", paths=["keep.txt"])
    refused(work, "lint", "not_found", paths=["--fix"])
    assert work("lint", paths=["src/app.py"]).data["configured"] is True
    assert work("static_analysis").data["configured"] is True


def test_dependencies(work):
    (work.tree / "package.json").write_text('{"dependencies": {"react": "^19"}}')
    (work.tree / "pom.xml").write_text(
        "<project><dependencies><dependency><groupId>g</groupId><artifactId>a</artifactId>"
        "</dependency></dependencies></project>"
    )
    found = {m["file"]: m["dependencies"] for m in work("dependencies").data["manifests"]}
    assert found == {"package.json": ["react@^19"], "pom.xml": ["g:a"], "pyproject.toml": ["rich>=13"]}


def test_quality_reports(tmp_path):
    empty = detect_quality_reports(tmp_path)
    assert empty.tests is None and empty.coverage is None
    (tmp_path / "target").mkdir()
    (tmp_path / "target/junit.xml").write_text(
        '<testsuites><testsuite tests="3" failures="1" errors="0" skipped="1"/></testsuites>'
    )
    (tmp_path / "coverage.xml").write_text('<coverage lines-covered="8" lines-valid="10"/>')
    (tmp_path / "lcov.info").write_text("LF:100\nLH:50\n")
    (tmp_path / "evil.xml").write_text(
        '<!DOCTYPE t [<!ENTITY a "aaaa">]><testsuite tests="9">&a;</testsuite>'
    )
    found = detect_quality_reports(tmp_path)
    assert (found.tests.tests, found.tests.failures, found.tests.skipped) == (3, 1, 1)
    assert (found.coverage.lines_covered, found.coverage.lines_total) == (8, 10)
    assert found.unreadable == ["evil.xml"]
