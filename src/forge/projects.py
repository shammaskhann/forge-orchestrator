"""Open any folder as a project: look at it, suggest checks, and register it."""

import json
from pathlib import Path

import yaml

from .config import Check, Paths, ProjectConfig, load_project
from .db import DB, now
from .workspace import GitError, git

IGNORE = """\
.env
.env.*
!.env.example
.venv/
node_modules/
__pycache__/
dist/
build/
target/
.dart_tool/
*.log
*.db
"""


def _repo_root(path: Path) -> Path | None:
    """The repository this folder belongs to. A folder that its parent repository ignores is on its own."""
    try:
        root = Path(git(path, "rev-parse", "--show-toplevel").strip()).resolve()
    except GitError:
        return None
    if root != path.resolve() and git(root, "check-ignore", str(path.resolve()), check=False).strip():
        return None
    return root


def suggest_checks(path: Path) -> tuple[list[Check], list[Check]]:
    """Guess (setup, checks) from the project's own files."""

    def has(name: str) -> bool:
        return (path / name).exists()

    setup, checks = [], []
    if has("package.json"):
        try:
            scripts = json.loads((path / "package.json").read_text("utf-8")).get("scripts") or {}
        except (ValueError, AttributeError):
            scripts = {}
        tool = "pnpm" if has("pnpm-lock.yaml") else "yarn" if has("yarn.lock") else "npm"
        install = [tool, "ci"] if has("package-lock.json") else [tool, "install"]
        setup.append(Check(name="install", command=install))
        for name in ("test", "lint", "build"):
            if name in scripts and "no test specified" not in str(scripts[name]):
                checks.append(Check(name=name, command=[tool, "run", name]))
    if has("uv.lock"):
        setup.append(Check(name="python-install", command=["uv", "sync", "--locked"]))
        checks.append(Check(name="python-tests", command=["uv", "run", "--no-sync", "pytest", "-q"]))
    elif has("pyproject.toml") or has("requirements.txt") or has("pytest.ini"):
        checks.append(Check(name="python-tests", command=["python", "-m", "pytest", "-q"]))
    if has("pom.xml"):
        tool = "./mvnw" if has("mvnw") or has("mvnw.cmd") else "mvn"
        checks.append(Check(name="maven", command=[tool, "-q", "verify"], timeout_seconds=1200))
    if has("build.gradle") or has("build.gradle.kts"):
        tool = "./gradlew" if has("gradlew") or has("gradlew.bat") else "gradle"
        checks.append(Check(name="gradle", command=[tool, "check"], timeout_seconds=1200))
    if has("pubspec.yaml"):
        setup.append(Check(name="pub-get", command=["flutter", "pub", "get"]))
        checks.append(Check(name="analyze", command=["flutter", "analyze"]))
        checks.append(Check(name="flutter-test", command=["flutter", "test"], timeout_seconds=1200))
    if has("Cargo.toml"):
        checks.append(Check(name="cargo-test", command=["cargo", "test"], timeout_seconds=1200))
    if has("go.mod"):
        checks.append(Check(name="go-test", command=["go", "test", "./..."]))
    return setup, checks


def suggest_paths(path: Path) -> Paths:
    """Where this kind of project keeps its tests, so nobody has to move them."""
    tests = list(Paths().tests)
    if any((path / f).exists() for f in ("pom.xml", "build.gradle", "build.gradle.kts")):
        tests += ["src/test/*", "*/src/test/*"]
    if (path / "pubspec.yaml").exists():
        tests += ["test/*", "integration_test/*"]
    if (path / "go.mod").exists():
        tests += ["*_test.go"]
    if (path / "package.json").exists():
        tests += ["test/*", "*__tests__/*", "*.test.*", "*.spec.*"]
    return Paths(tests=list(dict.fromkeys(tests)))


def with_usual_tests(cfg: ProjectConfig, repo: Path) -> ProjectConfig:
    """Also count this build tool's standard test folders as tests, whatever forge.yaml lists."""
    tests = list(dict.fromkeys(cfg.paths.tests + suggest_paths(repo).tests))
    return cfg.model_copy(update={"paths": cfg.paths.model_copy(update={"tests": tests})})


def inspect(folder: str) -> dict:
    path = Path(folder).expanduser()
    if not folder.strip() or not path.is_dir():
        raise GitError(f"there is no folder at {folder!r}")
    path = path.resolve()
    root = _repo_root(path)
    where = root or path
    configured = (where / "forge.yaml").exists()
    if configured:
        cfg = load_project(where)
        setup, checks, name = cfg.setup, cfg.checks, cfg.name
    else:
        (setup, checks), name = suggest_checks(where), where.name
    return {
        "path": str(where), "name": name, "git": root is not None, "configured": configured,
        "setup": [c.model_dump() for c in setup], "checks": [c.model_dump() for c in checks],
        "files": 0 if root else sum(1 for _ in where.iterdir()),
    }  # fmt: skip


def register(db: DB, repo: Path, cfg: ProjectConfig) -> int:
    db.run(
        """INSERT INTO projects (name, path, config, created_at) VALUES (?, ?, ?, ?)
           ON CONFLICT(path) DO UPDATE SET name = excluded.name, config = excluded.config""",
        cfg.name, str(repo), cfg.model_dump_json(), now(),
    )  # fmt: skip
    return db.one("SELECT id FROM projects WHERE path = ?", str(repo))["id"]


def save(db: DB, folder: str, name: str, setup: list[dict], checks: list[dict], create_git: bool) -> int:
    """Write and commit forge.yaml, then register the project."""
    path = Path(folder).resolve()
    repo = _repo_root(path)
    ours = ["forge.yaml"]
    if repo is None:
        if not create_git:
            raise GitError(f"{path} is not a git repository")
        git(path, "init", "-q", "-b", "main")
        repo = path
        if not (repo / ".gitignore").exists():
            (repo / ".gitignore").write_text(IGNORE, "utf-8")
        ours = ["-A"]
    known = load_project(repo) if (repo / "forge.yaml").exists() else None
    branch = known.base_branch if known else git(repo, "branch", "--show-current").strip() or "main"
    paths = known.paths if known else suggest_paths(repo)
    cfg = ProjectConfig(
        name=name.strip() or repo.name, base_branch=branch, setup=setup, checks=checks, paths=paths
    )
    if cfg != known:
        (repo / "forge.yaml").write_text(yaml.safe_dump(cfg.model_dump(), sort_keys=False), "utf-8")
    git(repo, "add", *ours)
    only = [] if ours == ["-A"] else ["--", "forge.yaml"]
    if git(repo, "status", "--porcelain", *only).strip():
        git(repo, "commit", "-q", "-m", "Add FORGE configuration", *only, hooks=True)
    return register(db, repo, cfg)


def uncommitted(repo: Path) -> list[str]:
    return git(repo, "status", "--porcelain").splitlines()


def commit_all(repo: Path) -> None:
    git(repo, "add", "-A", hooks=True)
    git(repo, "commit", "-q", "-m", "Save work before a FORGE run", hooks=True)
