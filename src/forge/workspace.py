"""Git worktrees, path rules, commits and merges. Agents never run git themselves."""

import subprocess
from collections.abc import Sequence
from fnmatch import fnmatch
from pathlib import Path

from .config import Paths
from .process import clean_env, git_program

# Never writable by an agent: secrets, CI, and files that steer git, FORGE or the engines.
PROTECTED = [
    ".env", ".env.*", "*/.env", "*/.env.*", "forge.yaml", ".git", ".git/*", ".gitattributes", ".gitmodules",
    ".github/*", ".gitlab-ci.yml", ".circleci/*", "azure-pipelines.yml", "jenkinsfile",
    ".claude/*", ".opencode/*", ".agents/*", "opencode.json*", ".mcp.json", ".forge/*",
]  # fmt: skip
# These decide how work is judged, so agents may not touch them either.
CHECK_CONFIG = [
    "ruff.toml", ".ruff.toml", "pytest.ini", "tox.ini", "setup.cfg", "mypy.ini", ".flake8", ".coveragerc",
    ".pre-commit-config.yaml", ".eslintrc*", "eslint.config.*", "jest.config.*", "vitest.config.*",
    "playwright.config.*", "mvnw", "mvnw.cmd", "gradlew", "gradlew.bat", "maven-wrapper.*", "gradle-wrapper.*",
]  # fmt: skip
# Writable only when the approved plan lists new dependencies.
MANIFESTS = [
    "pyproject.toml", "requirements*.txt", "uv.lock", "poetry.lock", "package.json", "package-lock.json",
    "pnpm-lock.yaml", "yarn.lock", "pom.xml", "build.gradle*", "pubspec.*", "cargo.*", "go.mod", "go.sum",
]  # fmt: skip


# Agents only have edit tools, so they mark a file for deletion with this as its whole content.
DELETE = "FORGE-DELETE-THIS-FILE"


class GitError(RuntimeError):
    pass


class MergeConflict(GitError):
    pass


def git(cwd: Path, *args: str, check: bool = True, hooks: bool = False) -> str:
    base = [git_program(), "-c", "core.longpaths=true", "-c", "core.quotepath=off"]
    if not hooks:  # FORGE commits unattended and runs its own checks
        base += ["-c", "core.hooksPath=/dev/null"]
    proc = subprocess.run(
        [*base, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=clean_env(),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),  # the app has no console to share
    )
    if check and proc.returncode:
        raise GitError(f"git {' '.join(args[:3])}: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout


def head(cwd: Path, ref: str = "HEAD") -> str:
    return git(cwd, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()


def snapshot(repo: Path) -> str:
    return head(repo) + "\n" + git(repo, "status", "--porcelain", "-uall")


def matches(path: str, patterns: list[str]) -> bool:
    return any(fnmatch(path.lower(), p.lower()) for p in patterns)


def _marked(path: Path) -> bool:
    small = path.is_file() and path.stat().st_size < 100
    return small and path.read_text("utf-8", errors="replace").strip() == DELETE


def violations(
    files: list[str], writes: str, paths: Paths, allow_manifests: bool, write_paths: Sequence[str] = ()
) -> list[str]:
    """Files an agent with this role was not allowed to touch."""
    bad = []
    for f in files:
        name = f.rsplit("/", 1)[-1]
        if matches(f, PROTECTED):
            bad.append(f"{f} (protected)")
        elif matches(f, paths.protected):
            bad.append(f"{f} (protected by the project)")
        elif matches(name, CHECK_CONFIG) or (name.lower() == "conftest.py" and writes != "tests"):
            bad.append(f"{f} (configures the checks; report the problem instead)")
        elif matches(name, MANIFESTS) and not (writes == "code" and allow_manifests):
            bad.append(f"{f} (dependency file; no new dependency was approved)")
        elif writes == "tests" and not matches(f, paths.tests):
            bad.append(f"{f} (only test files allowed)")
        elif writes == "docs" and not matches(f, paths.docs):
            bad.append(f"{f} (only documentation allowed)")
        elif writes == "code" and matches(f, paths.tests):
            bad.append(f"{f} (tests belong to the test engineer)")
        elif write_paths and not matches(f, write_paths):
            bad.append(f"{f} (outside this agent's own paths)")
    return bad


class Workspace:
    """The worktrees and branches of one workflow run."""

    def __init__(self, repo: Path, root: Path, run_id: str):
        self.repo, self.root, self.run_id = repo, root / run_id, run_id
        self.branch = f"forge/{run_id}"
        self.main = self.root / "main"

    def _add(self, path: Path, branch: str, start: str) -> Path:
        self._remove(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        git(self.repo, "worktree", "add", "-q", "-B", branch, str(path), start)
        return path

    def _remove(self, path: Path) -> None:
        if path.exists():
            git(self.repo, "worktree", "remove", "--force", str(path), check=False)
        git(self.repo, "worktree", "prune")

    def ensure_main(self, base_sha: str) -> Path:
        if not (self.main / ".git").exists():
            exists = git(self.repo, "branch", "--list", self.branch).strip()
            self._add(self.main, self.branch, self.branch if exists else base_sha)
        return self.main

    def task_branch(self, key: str) -> str:
        return f"{self.branch}-{key}"

    def task_dir(self, key: str) -> Path:
        return self.root / key

    def create_task(self, key: str) -> tuple[Path, str]:
        sha = head(self.main)
        return self._add(self.task_dir(key), self.task_branch(key), sha), sha

    def changed(self, cwd: Path) -> list[str]:
        def names() -> list[str]:
            git(cwd, "add", "-A")
            # No rename detection, so both the old and the new path are checked.
            out = git(cwd, "diff", "--cached", "--name-only", "--no-renames", "-z")
            return [f for f in out.split("\0") if f]

        marked = [cwd / f for f in names() if _marked(cwd / f)]
        for path in marked:
            path.unlink()
        return names()

    def save_patch(self, cwd: Path, dest: Path) -> bool:
        if not (cwd / ".git").exists():
            return False
        git(cwd, "add", "-A")
        patch = git(cwd, "diff", "--cached", "--binary")
        if patch:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(patch, "utf-8", newline="\n")
        return bool(patch)

    def reset(self, cwd: Path) -> None:
        git(cwd, "reset", "-q", "--hard")
        git(cwd, "clean", "-qfd")

    def commit(self, cwd: Path, agent: str, message: str) -> None:
        git(cwd, "add", "-A")
        who = ["-c", f"user.name=FORGE {agent}", "-c", "user.email=forge@localhost"]
        git(cwd, *who, "commit", "-q", "-m", message)

    def merge_task(self, key: str) -> None:
        self._merge(self.main, self.task_branch(key), f"Merge {key}")

    def _merge(self, cwd: Path, branch: str, message: str) -> None:
        who = ["-c", "user.name=FORGE", "-c", "user.email=forge@localhost"]
        try:
            git(cwd, *who, "merge", "-q", "--no-ff", "-m", message, branch)
        except GitError as e:
            files = git(cwd, "diff", "--name-only", "--diff-filter=U", check=False).split()
            git(cwd, "merge", "--abort", check=False)
            if files:
                raise MergeConflict(f"{branch} conflicts in: {', '.join(files)}") from e
            raise

    def committed(self, key: str, base_sha: str | None) -> bool:
        """True if the task's work was committed before a crash."""
        branch = self.task_branch(key)
        exists = git(self.repo, "branch", "--list", branch).strip()
        return bool(base_sha and exists and head(self.repo, branch) != base_sha)

    def drop_task(self, key: str) -> None:
        self._remove(self.task_dir(key))
        git(self.repo, "branch", "-q", "-D", self.task_branch(key), check=False)

    def diff(self, base_sha: str, *args: str) -> str:
        return git(self.main, "diff", *args, base_sha, "HEAD")

    def merge_to_base(self, base_branch: str) -> None:
        if git(self.repo, "branch", "--show-current").strip() != base_branch:
            raise GitError(f"check out {base_branch} in {self.repo} first")
        if git(self.repo, "status", "--porcelain").strip():
            raise GitError(f"{self.repo} has uncommitted changes; commit or stash them first")
        self._merge(self.repo, self.branch, f"Merge {self.branch}")

    def close(self) -> None:
        """Remove the worktree but keep the delivery branch."""
        self._remove(self.main)
