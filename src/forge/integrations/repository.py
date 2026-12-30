"""Look at a git repository, clone one, give each task its own worktree, and keep paths inside a folder."""

import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel

from ..config import ProjectConfig, load_project
from ..context import is_secret_path, redact
from ..process import clean_env, git_program, kill_tree
from ..projects import detect_stack, project_stack
from ..workspace import CHECK_CONFIG, PROTECTED, GitError, Workspace, git
from .endpoints import check_endpoint

# A repository's own settings must not make a plain `git status` start a program.
SAFE_GIT = ("-c", "core.fsmonitor=false")


class RepositoryError(GitError):
    pass


class UnsafePath(RepositoryError):
    pass


# ---- paths

_DEVICES = re.compile(r"(?:con|prn|aux|nul|conin\$|conout\$|clock\$|(?:com|lpt)[0-9¹²³])\Z", re.I)
_SHORT_NAME = re.compile(r"[^.]{0,6}~\d+(?:\.[^.]{0,3})?\Z")
_FORBIDDEN = re.compile(r'[\x00-\x1f<>:"|?*]')


def _check_part(part: str, shown: str) -> None:
    def refuse(why: str) -> UnsafePath:
        return UnsafePath(f"{shown!r}: {why}")

    if part == "..":
        raise refuse("'..' is not allowed")
    if _FORBIDDEN.search(part):
        raise refuse("drive letters, data streams and wildcard characters are not allowed")
    if part != part.rstrip(". "):
        raise refuse("Windows drops trailing dots and spaces")
    if _DEVICES.match(part.split(".")[0].rstrip(" ")):
        raise refuse("a device name")
    if _SHORT_NAME.match(part):
        raise refuse("looks like a short (8.3) name; use the full name")
    if part.lower() == ".git":
        raise refuse("git's own files are off limits")


def safe_path(root: Path, relative: str) -> Path:
    """The real location of `relative` under `root`, or UnsafePath."""
    text = str(relative).replace("\\", "/")
    if not text.strip() or text.startswith("/"):
        raise UnsafePath(f"{relative!r}: give a path relative to the project")
    parts = [p for p in text.split("/") if p not in ("", ".")]
    for part in parts:
        _check_part(part, str(relative))
    base = Path(root).resolve()
    try:
        found = base.joinpath(*parts).resolve()  # follows links and junctions
    except (OSError, RuntimeError) as e:
        raise UnsafePath(f"{relative!r}: cannot be resolved") from e
    if not found.is_relative_to(base):
        raise UnsafePath(f"{relative!r}: leads outside the project")
    if any(p.lower() == ".git" for p in found.relative_to(base).parts):
        raise UnsafePath(f"{relative!r}: git's own files are off limits")
    return found


# ---- running git with a limit, and locks


def run_bounded(
    argv: list[str], cwd: Path, timeout: float, max_bytes: int = 4 * 2**20
) -> tuple[int, str, str, bool]:
    """(exit code, stdout, stderr, stopped early). The whole process tree is killed at a limit."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        child = subprocess.Popen(
            argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=err, env=clean_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )  # fmt: skip
        end = time.monotonic() + timeout
        stopped = False
        try:
            while child.poll() is None:
                if time.monotonic() > end or os.fstat(out.fileno()).st_size > max_bytes:
                    stopped = True
                    break
                time.sleep(0.02)
        finally:
            if child.poll() is None:
                kill_tree(child.pid)
            child.wait()
        texts = []
        for f, limit in ((out, max_bytes), (err, 64 * 2**10)):
            f.seek(0)
            texts.append(f.read(limit).decode("utf-8", "replace"))
    return child.returncode, texts[0], texts[1], stopped


def try_lock(handle) -> bool:
    """Lock an open file against every other handle; the system releases it if the process dies."""
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


@contextmanager
def file_lock(path: Path, timeout: float = 60) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:  # closing it unlocks
        end = time.monotonic() + timeout
        while not try_lock(handle):
            if time.monotonic() > end:
                raise RepositoryError(f"another FORGE process is still using {path.name}")
            time.sleep(0.05)
        yield


# ---- looking


class CommitInfo(BaseModel):
    sha: str
    author: str
    date: str
    subject: str


class GitWorktree(BaseModel):
    path: str
    branch: str | None = None
    head: str | None = None


class RepositoryInfo(BaseModel):
    root: str
    branch: str | None  # None: detached
    head: str | None  # None: no commit yet
    remotes: dict[str, str]
    clean: bool
    changed_files: int
    recent_commits: list[CommitInfo]
    stack: list[str]
    protected_paths: list[str]
    setup_commands: dict[str, list[str]] = {}
    check_commands: dict[str, list[str]] = {}
    config_error: str | None = None
    worktrees: list[GitWorktree] = []


def strip_credentials(url: str) -> str:
    if "://" not in url:
        return redact(url)
    try:
        parts = urlsplit(url)
    except ValueError:
        return "[unreadable address]"
    return redact(urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, "", "")))


def require_root(repo: Path) -> Path:
    root = Path(repo).resolve()
    if not root.is_dir():
        raise RepositoryError(f"there is no folder at {str(repo)!r}")
    try:
        top = Path(git(root, *SAFE_GIT, "rev-parse", "--show-toplevel").strip()).resolve()
    except GitError:
        raise RepositoryError(f"{root} is not a git repository") from None
    if top != root:
        raise RepositoryError(f"{root} is not the top of its repository ({top})")
    return root


def changed_entries(cwd: Path) -> list[tuple[str, str]]:
    """(status letters, path) of everything uncommitted."""
    out = git(cwd, *SAFE_GIT, "status", "--porcelain", "-z", "-uall", "--no-renames")
    return [(entry[:2], entry[3:]) for entry in out.split("\0") if entry]


def _worktrees(repo: Path) -> list[GitWorktree]:
    found: list[GitWorktree] = []
    for line in git(repo, "worktree", "list", "--porcelain").splitlines():
        key, _, value = line.partition(" ")
        if key == "worktree":
            found.append(GitWorktree(path=value))
        elif key == "HEAD":
            found[-1].head = value
        elif key == "branch":
            found[-1].branch = value.removeprefix("refs/heads/")
    return found


def inspect(repo: Path) -> RepositoryInfo:
    root = require_root(repo)
    head = git(root, "rev-parse", "--verify", "-q", "HEAD", check=False).strip() or None
    remotes = {}
    for line in git(root, "config", "--get-regexp", r"^remote\..*\.url$", check=False).splitlines():
        key, _, url = line.partition(" ")
        remotes[key.removeprefix("remote.").removesuffix(".url")] = strip_credentials(url)
    commits = []
    if head:
        log = git(root, *SAFE_GIT, "log", "-10", "--no-show-signature", "--format=%H%x1f%an%x1f%aI%x1f%s")
        for line in log.splitlines():
            sha, author, date, subject = line.split("\x1f", 3)
            commits.append(CommitInfo(sha=sha, author=author, date=date, subject=redact(subject)))
    cfg: ProjectConfig | None = None
    error = None
    if (root / "forge.yaml").is_file():
        try:
            cfg = load_project(root)
        except Exception as e:  # any bad file is a fact to report, not a reason to fail
            error = redact(str(e))[:500]
    changed = changed_entries(root)
    return RepositoryInfo(
        root=str(root),
        branch=git(root, "branch", "--show-current").strip() or None,
        head=head,
        remotes=remotes,
        clean=not changed,
        changed_files=len(changed),
        recent_commits=commits,
        stack=project_stack(cfg, root) if cfg else detect_stack(root),
        protected_paths=[*PROTECTED, *CHECK_CONFIG, *(cfg.paths.protected if cfg else [])],
        setup_commands={c.name: c.command for c in cfg.setup} if cfg else {},
        check_commands={c.name: c.command for c in cfg.checks} if cfg else {},
        config_error=error,
        worktrees=_worktrees(root),
    )


# ---- cloning


def clone(url: str, dest_parent: Path, name: str, *, timeout: float = 600) -> Path:
    """Copy an https repository, or a local one the user named, into a new folder."""
    if not url or url.startswith("-") or "::" in url or re.search(r"[\x00-\x1f]", url):
        raise RepositoryError("that is not an address FORGE will clone")
    if "://" in url:
        if urlsplit(url).scheme.lower() != "https":
            raise RepositoryError("only https addresses and local folders can be cloned")
        check_endpoint(url)
        source, protocol = url, "https"
    else:
        local = Path(url)
        if url.startswith(("\\\\", "//")) or not local.is_absolute() or not local.is_dir():
            raise RepositoryError("a local source must be the full path of a folder on this PC")
        source, protocol = str(require_root(local)), "file"
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}", name):
        raise RepositoryError(f"{name!r} is not a usable folder name")
    parent = Path(dest_parent).resolve()
    if not parent.is_dir():
        raise RepositoryError(f"there is no folder at {str(dest_parent)!r}")
    target = safe_path(parent, name)
    if os.path.lexists(parent / name):
        raise RepositoryError(f"{target} already exists")
    settings = [
        "core.hooksPath=/dev/null", "core.longpaths=true", "protocol.allow=never",
        f"protocol.{protocol}.allow=always", "credential.helper=", "credential.interactive=never",
        "core.askPass=", "http.followRedirects=false",
    ]  # fmt: skip
    argv = [git_program(), *(a for s in settings for a in ("-c", s)), "clone", "-q", "--template=",
            "--no-recurse-submodules", "--no-hardlinks", "--", source, str(target)]  # fmt: skip
    code, _, err, stopped = run_bounded(argv, parent, timeout)
    if stopped:
        raise RepositoryError("cloning took too long and was stopped; remove the partial folder")
    if code:
        raise RepositoryError(f"clone failed: {redact(err.strip())[-500:]}")
    return target


# ---- worktrees


class TaskWorktree(BaseModel):
    task: str
    branch: str
    path: str
    state: str  # clean, dirty, committed (not merged yet), merged or missing
    changed_files: int = 0
    unmerged_commits: int = 0
    can_clean_up: bool = False
    reason: str = ""  # why it cannot


def _is_link(path: str | os.PathLike) -> bool:
    return os.path.islink(path) or os.path.isjunction(path)


def _unlink_links(folder: Path) -> None:
    """Remove links and junctions themselves, so that no later delete can walk through them."""
    for entry in list(os.scandir(folder)):
        if _is_link(entry.path):
            try:
                os.rmdir(entry.path)
            except OSError:
                os.unlink(entry.path)
        elif entry.is_dir(follow_symlinks=False):
            _unlink_links(Path(entry.path))


class WorktreeManager:
    """One worktree and branch for each task, under `root`. Safe to use from several processes."""

    def __init__(self, repo: Path, root: Path, run_id: str = "wt"):
        self.repo = require_root(repo)
        self.space = Workspace(self.repo, Path(root).resolve(), run_id)
        self.root = self.space.root
        if self.root.is_relative_to(self.repo):
            raise RepositoryError("worktrees must live outside the repository")
        common = git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
        self._lock_file = Path(common) / "forge-worktrees.lock"

    def _record_file(self, key: str) -> Path:
        return self.root / ".state" / f"{key}.json"

    def _check_key(self, key: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", key) or _DEVICES.match(key):
            raise RepositoryError(f"{key!r} is not a usable task key")

    def _record(self, key: str) -> dict:
        self._check_key(key)
        try:
            data = json.loads(self._record_file(key).read_text("utf-8"))
        except FileNotFoundError:
            raise RepositoryError(f"task {key!r} has no worktree") from None
        if data["task"] != key:  # the file system ignores case
            raise RepositoryError(f"task {key!r} has no worktree")
        return data

    def _write(self, record: dict) -> None:
        path = self._record_file(record["task"])
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(record), "utf-8")
        os.replace(temp, path)

    def _dir(self, key: str) -> Path:
        path = self.space.task_dir(key)
        if _is_link(path) or path.resolve().parent != self.root.resolve():
            raise UnsafePath(f"the worktree of {key!r} is not inside {self.root}")
        return path

    def create(self, key: str) -> TaskWorktree:
        self._check_key(key)
        with file_lock(self._lock_file):
            path, branch = self.space.task_dir(key), self.space.task_branch(key)
            branches = git(self.repo, "branch", "--list", "--format=%(refname:short)").lower().split()
            if self._record_file(key).exists() or os.path.lexists(path):
                raise RepositoryError(f"task {key!r} already has a worktree")
            if branch.lower() in branches:  # reusing it would reset somebody's commits
                raise RepositoryError(f"the branch {branch} already exists")
            base = git(self.repo, "rev-parse", "--verify", "HEAD^{commit}").strip()
            self.space._add(path, branch, base)
            self._write({"task": key, "base": base, "patch": None})
        return self.status(key)

    def status(self, key: str) -> TaskWorktree:
        self._record(key)
        path, branch = self._dir(key), self.space.task_branch(key)
        info = TaskWorktree(task=key, branch=branch, path=str(path), state="missing")
        if git(self.repo, "branch", "--list", branch).strip():
            info.unmerged_commits = int(git(self.repo, "rev-list", "--count", f"HEAD..refs/heads/{branch}"))
        if (path / ".git").exists():
            info.changed_files = len(changed_entries(path))
            made = git(self.repo, "rev-list", "--count", f"{self._record(key)['base']}..refs/heads/{branch}")
            if info.changed_files:
                info.state = "dirty"
            elif info.unmerged_commits:
                info.state = "committed"
            else:
                info.state = "merged" if int(made) else "clean"
        reasons = []
        if info.changed_files:
            reasons.append(f"{info.changed_files} uncommitted file(s)")
        if info.unmerged_commits:
            reasons.append(f"{info.unmerged_commits} unmerged commit(s)")
        info.can_clean_up, info.reason = not reasons, ", ".join(reasons)
        return info

    def list(self) -> "list[TaskWorktree]":
        records = sorted((self.root / ".state").glob("*.json"))
        return [self.status(p.stem) for p in records]

    def _stage(self, key: str) -> Path:
        path = self._dir(key)
        if not (path / ".git").exists():
            raise RepositoryError(f"the worktree of {key!r} is gone")
        git(path, *SAFE_GIT, "add", "-A")
        return path

    def diff(self, key: str) -> str:
        """Everything the task changed since it began, committed or not, with secrets left out."""
        base = self._record(key)["base"]
        with file_lock(self._lock_file):
            path = self._stage(key)
            names = git(path, "diff", "--cached", "--name-only", "--no-renames", "-z", base).split("\0")
            shown = [f":(literal){n}" for n in names if n and not is_secret_path(n)]
            if not shown:
                return ""
            args = ("diff", "--cached", "--no-ext-diff", "--no-textconv", "--no-renames", base, "--", *shown)
            return redact(git(path, *args))

    def _fingerprint(self, path: Path) -> str:
        return git(path, "rev-parse", "HEAD").strip() + " " + git(path, "write-tree").strip()

    def capture_patch(self, key: str, dest: Path) -> bool:
        """Save the task's whole change as a patch that `git apply` accepts. False: nothing to save."""
        record = self._record(key)
        dest = Path(dest).resolve()
        if dest.is_relative_to(self.root.resolve()):
            raise RepositoryError("save the patch outside the worktrees")
        with file_lock(self._lock_file):
            path = self._stage(key)
            dest.parent.mkdir(parents=True, exist_ok=True)
            # git writes the file itself, so line endings and binary content stay exactly as they are.
            git(path, "diff", "--cached", "--binary", "--no-renames", "--no-ext-diff", "--no-textconv",
                f"--output={dest}", record["base"])  # fmt: skip
            saved = dest.stat().st_size > 0
            record["patch"] = {"path": str(dest), "of": self._fingerprint(path), "size": dest.stat().st_size}
            self._write(record)
        return saved

    def prepare_commit(self, key: str, message: str, files: "list[str] | None" = None) -> str:
        """Commit the named files (or everything) on the task's branch. Nothing is pushed."""
        self._record(key)
        if not message.strip():
            raise RepositoryError("a commit needs a message")
        with file_lock(self._lock_file):
            path = self._dir(key)
            git(path, "reset", "-q")
            changed = [name for _, name in changed_entries(path)]
            if files is not None:
                wanted = [safe_path(path, f).relative_to(path.resolve()).as_posix() for f in files]
                if unknown := [f for f in wanted if f not in changed]:
                    raise RepositoryError(f"not changed: {', '.join(unknown)}")
                changed = wanted
            if secret := [f for f in changed if is_secret_path(f)]:
                raise RepositoryError(f"secret files are never committed: {', '.join(secret)}")
            if not changed:
                raise RepositoryError("there is nothing to commit")
            git(path, *SAFE_GIT, "add", "-A", "--", *(f":(literal){f}" for f in changed))
            who = ["-c", "user.name=FORGE", "-c", "user.email=forge@localhost"]
            git(path, *SAFE_GIT, *who, "commit", "-q", f"--message={message}")
            return git(path, "rev-parse", "HEAD").strip()

    def cleanup(self, key: str, *, force: bool = False) -> None:
        """Remove a task's worktree and branch. Unsaved work goes only with force and a current patch."""
        record = self._record(key)
        with file_lock(self._lock_file):
            info, path = self.status(key), self._dir(key)
            exists = (path / ".git").exists()
            if not info.can_clean_up:
                if not force:
                    raise RepositoryError(f"not cleaned up: {info.reason}")
                patch = record.get("patch")
                if not patch or not exists:
                    raise RepositoryError("save a patch first")
                saved = Path(patch["path"])
                git(path, *SAFE_GIT, "add", "-A")
                current = saved.is_file() and saved.stat().st_size == patch["size"]
                if not current or self._fingerprint(path) != patch["of"]:
                    raise RepositoryError("the saved patch is missing or older than the work; save it again")
            if os.path.isdir(path):
                _unlink_links(path)
            self.space.drop_task(key)
            if os.path.lexists(path):
                raise RepositoryError(f"{path} could not be removed; something may still be using it")
            self._record_file(key).unlink()
