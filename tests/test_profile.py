"""The project profile: finding the stack, keeping settings, checking them, and guarding paths."""

import sys
from pathlib import Path

import pytest

from forge import projects
from forge.config import Check, Paths, ProjectConfig, Settings, load_project
from forge.db import DB
from forge.lint import check_project
from forge.registry import Registry
from forge.workspace import git, violations


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, "utf-8")


@pytest.mark.parametrize(
    ("files", "stack"),
    [
        ({"requirements.txt": "fastapi>=0.1\nuvicorn\n"}, ["fastapi", "python"]),
        ({"api/pyproject.toml": '[project]\ndescription = "Flask helpers"\ndependencies = ["django"]\n'},
         ["django", "python"]),
        ({"src/app.py": ""}, ["python"]),
        ({"web/package.json": '{"dependencies": {"next": "1", "react": "1"}}', "web/tsconfig.json": "{}"},
         ["nextjs", "node", "react", "typescript"]),
        ({"package.json": '{"dependencies": {"@angular/core": "1", "vue": "1", "express": "1"}}'},
         ["angular", "express", "node", "vue"]),
        ({"package.json": "{broken"}, []),
        ({"pom.xml": "<artifactId>spring-boot-starter</artifactId>"}, ["java", "maven", "spring-boot"]),
        ({"build.gradle.kts": 'plugins { kotlin("jvm") }'}, ["gradle", "java", "kotlin"]),
        ({"pubspec.yaml": "dependencies:\n  flutter:\n    sdk: flutter\n"}, ["dart", "flutter"]),
        ({"Cargo.toml": "", "go.mod": "", "db/schema.sql": "", "Dockerfile": ""},
         ["docker", "go", "rust", "sql"]),
        ({"node_modules/x/package.json": "{}", "node_modules/a.py": "", ".venv/a.py": "", "a/b/c.py": ""}, []),
    ],
)  # fmt: skip
def test_detect_stack(tmp_path, files, stack):
    for name, text in files.items():
        write(tmp_path / name, text)
    assert projects.detect_stack(tmp_path) == stack


def config(**kw) -> ProjectConfig:
    return ProjectConfig(**{"name": "p", "checks": [Check(name="t", command=[sys.executable])]} | kw)


def test_project_stack_prefers_forge_yaml(tmp_path):
    write(tmp_path / "go.mod", "")
    assert projects.project_stack(config(), tmp_path) == ["go"]
    assert projects.project_stack(config(stack=["Rust", "java", "rust"]), tmp_path) == ["java", "rust"]


def test_save_keeps_the_profile(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    db = DB(tmp_path / "forge.db")
    step = {"name": "t", "command": ["python"]}
    projects.save(db, str(repo), "p", [], [step], create_git=True)
    plain = (repo / "forge.yaml").read_text("utf-8")
    assert not any(word in plain for word in ("stack", "conventions", "protected", "resolutions"))
    extra = {
        "stack": ["python"], "architecture": "layers", "conventions": ["typed"], "skills": ["debugging"],
        "resolutions": {"r": "debugging"}, "paths": Paths(protected=["infra/**"]).model_dump(),
    }  # fmt: skip
    known = load_project(repo).model_dump() | extra
    write(repo / "forge.yaml", ProjectConfig.model_validate(known).model_dump_json())
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "profile")
    projects.save(db, str(repo), "renamed", [], [step], create_git=False)
    saved = load_project(repo)
    assert saved == ProjectConfig.model_validate(known | {"name": "renamed"})


def test_check_project_accepts_a_good_one(tmp_path):
    assert check_project(tmp_path, config()) == []


def test_check_project_paths_secrets_and_commands(tmp_path):
    token = "ghp_" + "a1B2c3D4" * 5
    cfg = config(
        paths=Paths(tests=["/abs"], docs=["C:/docs"], protected=["../up", ""]),
        architecture=f"use {token}",
        setup=[Check(name="t", command=["login", f"--token={token}"])],
        checks=[Check(name="t", command=["no-such-program-xyz"])],
    )
    found = check_project(tmp_path, cfg)
    errors = "\n".join(str(p) for p in found if p.level == "error")
    for part in ("paths.tests", "paths.docs", "'../up'", "''", "architecture seems", "two checks"):
        assert part in errors
    warnings = "\n".join(str(p) for p in found if p.level == "warning")
    assert "environment variable" in warnings and "cannot find 'no-such-program-xyz'" in warnings
    assert token not in errors + warnings


def test_check_project_against_the_registry(tmp_path):
    write(tmp_path / "config/capabilities.yaml", "capabilities: []\n")
    for name, extra in {"pol": "policy: true\nrules: {secrets: never}\n", "a": "rules: {style: x}\n",
                        "idle": "enabled: false\n"}.items():  # fmt: skip
        write(
            tmp_path / f"skills/global/{name}/SKILL.md", f"---\nname: {name}\ndescription: d\n{extra}---\nb\n"
        )
    registry = Registry.load(Settings(), root=tmp_path, strict=False)
    good = config(skills=["a"], resolutions={"style": "a", "secrets": "pol"})
    assert check_project(tmp_path, good, registry) == []
    bad = config(skills=["gone", "idle"], resolutions={"secrets": "a", "style": "nope", "unknown": "a"})
    found = check_project(tmp_path, bad, registry)
    errors = "\n".join(str(p) for p in found if p.level == "error")
    for part in ("no skill called gone", "global.idle is off", "is policy", "no skill called nope"):
        assert part in errors
    assert [p.level for p in found if "resolutions.unknown" in p.message] == ["warning"]


def test_violations_protected_and_own_paths():
    paths = Paths(protected=["infra/*"])
    assert violations(["infra/a.tf"], "code", paths, False) == ["infra/a.tf (protected by the project)"]
    assert violations([".forge/skills/x/SKILL.md"], "code", paths, False)[0].endswith("(protected)")
    assert violations([".forge-context/changes.diff"], "code", paths, False) == []
    own = violations(["web/a.js", "api/b.py"], "code", paths, False, ["web/*"])
    assert own == ["api/b.py (outside this agent's own paths)"]
    assert violations(["api/b.py"], "code", paths, False) == []
