"""Open any folder as a project: look at it, suggest checks, and register it."""

import json
import re
from pathlib import Path

import yaml

from .config import Check, Paths, ProjectConfig, load_project
from .contract import sha256
from .db import DB, now
from .definitions import Problem, RegistryError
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


# ---- what the project is made of

_SKIPPED = {"node_modules", ".venv", "build", "dist", "target"}
_MAX_MANIFEST = 200_000
# A dependency at the start of a line or of a quoted requirement, not a word in a description.
_PYTHON_WEB = re.compile(r"""(?:^|["'])\s*(fastapi|flask|django)(?=\s*(?:[\[<>=~!;,@"'#]|$))""", re.I | re.M)
_PYTHON_FILES = ("pyproject.toml", "setup.py", "setup.cfg", "pipfile")
_OTHER_FILES = ("package.json", "pom.xml", "build.gradle", "build.gradle.kts", "pubspec.yaml")
_BY_NAME = {
    "tsconfig.json": "typescript", "cargo.toml": "rust", "go.mod": "go", "docker-compose.yml": "docker",
    "docker-compose.yaml": "docker", "compose.yml": "docker", "compose.yaml": "docker",
}  # fmt: skip
_NPM = {
    "typescript": "typescript", "react": "react", "next": "nextjs", "vue": "vue",
    "@angular/core": "angular", "express": "express",
}  # fmt: skip


def _manifest_tags(path: Path) -> set[str]:
    """What one file says about the stack. Nothing is run; a file that cannot be read says nothing."""
    name = path.name.lower()
    if name in _BY_NAME:
        return {_BY_NAME[name]}
    if name.startswith("dockerfile"):
        return {"docker"}
    if name.endswith(".sql"):
        return {"sql"}
    python = name in _PYTHON_FILES or (name.startswith("requirements") and name.endswith(".txt"))
    tags = {"python"} if python or name.endswith(".py") else set()
    if not (python or name in _OTHER_FILES):
        return tags
    try:
        if path.stat().st_size >= _MAX_MANIFEST:
            return tags
        text = path.read_text("utf-8-sig")
        if name == "package.json":
            data = json.loads(text)
            used = {**(data.get("dependencies") or {}), **(data.get("devDependencies") or {})}
            return {"node"} | {tag for dep, tag in _NPM.items() if dep in used}
    except (OSError, ValueError, TypeError, AttributeError):
        return tags
    if python:
        return tags | {m.lower() for m in _PYTHON_WEB.findall(text)}
    if name == "pubspec.yaml":
        return {"dart"} | ({"flutter"} if re.search(r"sdk:\s*flutter", text) else set())
    tags = {"java", "maven" if name == "pom.xml" else "gradle"}
    if "spring-boot" in text or "org.springframework.boot" in text:
        tags.add("spring-boot")
    if re.search(r"org\.jetbrains\.kotlin|kotlin\(|kotlin-(?:android|stdlib|maven)", text):
        tags.add("kotlin")
    return tags


def _entries(folder: Path) -> list[Path]:
    try:
        return sorted(folder.iterdir())
    except OSError:
        return []


def detect_stack(repo: Path) -> list[str]:
    """Stack names found in the files at the top of the project and one folder down."""
    top = _entries(repo)
    folders = [p for p in top if p.is_dir() and not p.name.startswith(".") and p.name not in _SKIPPED]
    files = [p for p in [*top, *(f for d in folders for f in _entries(d))] if p.is_file()]
    return sorted(set().union(*map(_manifest_tags, files)))


def project_stack(cfg: ProjectConfig, repo: Path) -> list[str]:
    """What forge.yaml says, else what the files show."""
    return sorted({s.lower() for s in cfg.stack}) or detect_stack(repo)


def _as_yaml(cfg: ProjectConfig) -> str:
    """forge.yaml without the optional settings nobody has set."""
    data = cfg.model_dump()
    for field in ("stack", "architecture", "conventions", "skills", "resolutions"):
        if not data[field]:
            del data[field]
    if not data["paths"]["protected"]:
        del data["paths"]["protected"]
    return yaml.safe_dump(data, sort_keys=False)


def check(repo: Path, cfg: ProjectConfig) -> list[Problem]:
    """Problems in the profile and the project's own skills. Errors are raised, warnings returned."""
    from .lint import check_project
    from .registry import Registry

    found = Registry.load(project=repo, strict=False)
    problems = [*found.problems, *check_project(repo, cfg, found)]
    if errors := [p for p in problems if p.level == "error"]:
        raise RegistryError(errors)
    return problems


def register(db: DB, repo: Path, cfg: ProjectConfig) -> int:
    check(repo, cfg)
    db.run(
        """INSERT INTO projects (name, path, config, created_at) VALUES (?, ?, ?, ?)
           ON CONFLICT(path) DO UPDATE SET name = excluded.name, config = excluded.config""",
        cfg.name, str(repo), cfg.model_dump_json(), now(),
    )  # fmt: skip
    project = db.one("SELECT id FROM projects WHERE path = ?", str(repo))["id"]
    from .registry_store import RegistryStore

    digest = sha256(cfg.model_dump_json())
    RegistryStore(db).record_project(project, str(repo / "forge.yaml"), project_stack(cfg, repo), digest)
    return project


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
    edited = {"name": name.strip() or repo.name, "base_branch": branch, "setup": setup, "checks": checks}
    # What the form does not show is kept from the known forge.yaml.
    kept = known.model_dump() if known else {"paths": suggest_paths(repo)}
    cfg = ProjectConfig.model_validate(kept | edited)
    check(repo, cfg)
    if cfg != known:
        (repo / "forge.yaml").write_text(_as_yaml(cfg), "utf-8")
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
