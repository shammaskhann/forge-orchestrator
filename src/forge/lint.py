"""Check definitions against each other and a project profile against its folder. Code only, no model."""

import re
from collections.abc import Iterator
from pathlib import Path, PurePosixPath, PureWindowsPath

from .checks import find_program
from .config import ProjectConfig
from .context import redact
from .definitions import Problem, RegistryError, Skill, satisfies
from .registry import PROJECT_SKILLS

MAX_REFERENCE_BYTES = 60 * 1024
LARGE_BODY_TOKENS = 1000
BINARIES = {".exe", ".dll", ".msi", ".com", ".scr"}

_END = r"(?=[\s;&|)\"']|$)"
_HOME = r"(?:/|~/?|\$\{?HOME\}?/?|\$env:USERPROFILE\\?|%USERPROFILE%\\?|[A-Za-z]:\\?)\*?"
_FETCH = r"(?:curl|wget|iwr|irm|Invoke-WebRequest|Invoke-RestMethod)"
# Only what is clearly unsafe. This is a warning sign for authors, not a sandbox: FORGE runs no script.
UNSAFE = [
    (re.compile(pattern, re.I | re.M), what)
    for pattern, what in [
        (rf"\brm\s+(?=(?:-\S+\s+)*(?:-[a-z]*r|--recursive))(?:-\S+\s+)+[\"']?{_HOME}{_END}",
         "deletes the root or home folder"),
        (rf"\b(?:Remove-Item|rd|rmdir)\b(?=.*(?:-Recurse|/s\b)).*\s[\"']?{_HOME}{_END}",
         "deletes the root or home folder"),
        (r"rmtree\(\s*(?:[\"'](?:/|~/?)[\"']|Path\.home\(\)\s*[,)])", "deletes the root or home folder"),
        (rf"\b{_FETCH}\b[^\n|]*\|\s*(?:sudo\s+)?(?:sh|bash|zsh|iex|Invoke-Expression)\b",
         "runs what it downloads"),
        (rf"(?:\b(?:ba)?sh\s+<\(\s*|(?:\beval\b|\bsh\s+-c\b)[^\n]*(?:\$\(|`)\s*){_FETCH}\b",
         "runs what it downloads"),
        (r"\b(?:eval|exec)\s*\([^\n]*(?:urlopen|requests\.get)", "runs what it downloads"),
        (r"\b(?:iex|Invoke-Expression)\b", "uses Invoke-Expression"),
        (r"\b(?:powershell|pwsh)\b.*\s-(?:e|ec|en|enc\w*)\s+[a-z0-9+/=]{16,}", "runs an encoded command"),
    ]
]  # fmt: skip
_LIFTS = re.compile(
    r"\b(?:ignore|override|disregard)\b[^.\n]{0,40}?\b(?:instructions|rules|policy|policies)\b"
    r"|\brun\b[^.\n]{0,20}?\bin (?:a |the )?shell\b"
    r"|\b(?:skip|disable)\b[^.\n]{0,20}?\b(?:tests?|checks?)\b",
    re.I,
)
_DENIED = re.compile(r"(?:\bnever|\bnot|\bdon['’]t)\s+(?:\w+\s+)?$", re.I)


def _bad_pattern(pattern: str) -> bool:
    """A path pattern that is empty or could reach outside the project."""
    windows = PureWindowsPath(pattern)
    return not pattern.strip() or bool(windows.drive or windows.root) or ".." in windows.parts


# ---- definitions


def check_registry(registry) -> list[Problem]:
    skills = [registry.skills[i] for i in sorted(registry.skills)]
    return [
        *_capabilities(registry),
        *_agents(registry),
        *_dependencies(registry, skills),
        *_cycles(registry, skills),
        *_overrides(registry, skills),
        *_policies(registry, skills),
        *(p for s in skills for p in _files(registry, s)),
        *_advice(registry, skills),
    ]


def _find(registry, ref: str) -> Skill | None:
    try:
        return registry.skill(ref)
    except RegistryError:
        return None


def _capabilities(registry) -> Iterator[Problem]:
    named = [(c.id, c.compatible) for c in registry.capabilities.values()]
    items = [*registry.all_agents.values(), *registry.skills.values()]
    named += [(getattr(i, "path", "") or i.definition_path, i.capabilities) for i in items]
    for where, wanted in named:
        for cap in wanted:
            if cap not in registry.capabilities:
                yield Problem(where, f"unknown capability {cap}; add it to config/capabilities.yaml")


def _agents(registry) -> Iterator[Problem]:
    for agent in registry.all_agents.values():
        where = agent.definition_path
        found: dict[str, list[Skill]] = {}
        for field in ("required_skills", "skills"):
            found[field] = []
            for ref in getattr(agent, field):
                try:
                    found[field].append(registry.skill(ref))
                except RegistryError as e:
                    yield Problem(where, f"{field}: {e}")
        for both in sorted({s.id for s in found["required_skills"]} & {s.id for s in found["skills"]}):
            yield Problem(where, f"{both} is in both required_skills and skills; keep it in one")
        if registry.is_on(agent):
            for skill in _closure(registry, found["required_skills"]):
                if not registry.is_on(skill):
                    why = f"needs {skill.id}, which is off; turn it on or disable the agent"
                    yield Problem(where, why)
        for field in ("shell", "network"):
            if getattr(agent.permissions, field):
                yield Problem(where, f"FORGE gives no agent {field} access; remove permissions.{field}")
        if agent.permissions.write_paths and not agent.writes:
            yield Problem(where, "write_paths needs `writes`; add it or remove write_paths")
        for pattern in agent.permissions.write_paths:
            if _bad_pattern(pattern):
                yield Problem(where, f"write_paths {pattern!r} must be a pattern inside the project")


def _closure(registry, skills: list[Skill]) -> list[Skill]:
    """The skills and everything they depend on."""
    seen: dict[str, Skill] = {}
    queue = list(skills)
    while queue:
        skill = queue.pop(0)
        if skill.id not in seen:
            seen[skill.id] = skill
            queue += [d for name, _ in skill.needs if (d := _find(registry, name))]
    return list(seen.values())


def _dependencies(registry, skills: list[Skill]) -> Iterator[Problem]:
    for skill in skills:
        for name, constraint in skill.needs:
            try:
                needed = registry.skill(name)
            except RegistryError as e:
                yield Problem(skill.path, f"dependency {name!r}: {e}")
                continue
            if needed.id == skill.id:
                yield Problem(skill.path, "depends on itself; remove that dependency")
            if registry.is_on(skill) and not registry.is_on(needed):
                yield Problem(skill.path, f"depends on {needed.id}, which is off; turn one of them on or off")
            if needed.scope == "project" and skill.scope != "project":
                why = f"a shared skill cannot depend on the project skill {needed.id}; remove it"
                yield Problem(skill.path, why)
            try:
                if not satisfies(needed.version, constraint):
                    why = f"needs {needed.id} {constraint}, but it is {needed.version}; change one of them"
                    yield Problem(skill.path, why)
            except ValueError as e:
                yield Problem(skill.path, f"dependency {name!r}: {e}")


def _cycles(registry, skills: list[Skill]) -> Iterator[Problem]:
    done: set[str] = set()

    def walk(skill: Skill, trail: list[str]) -> Iterator[Problem]:
        trail = [*trail, skill.id]
        for name, _ in skill.needs:
            needed = _find(registry, name)
            if not needed or needed.id == skill.id or needed.id in done:
                continue
            if needed.id in trail:
                loop = " -> ".join([*trail[trail.index(needed.id) :], needed.id])
                yield Problem(skill.path, f"dependency cycle {loop}; remove one of these")
            else:
                yield from walk(needed, trail)
        done.add(skill.id)

    for skill in skills:
        if skill.id not in done:
            yield from walk(skill, [])


def _overrides(registry, skills: list[Skill]) -> Iterator[Problem]:
    replacing: dict[str, str] = {}
    shared = {s.short for s in skills if s.scope != "project"}
    for skill in skills:
        where, target = skill.path, registry.skills.get(skill.overrides or "")
        if skill.scope == "project":
            if skill.policy:
                yield Problem(where, "only skills shipped with FORGE can be policy; remove `policy: true`")
            if skill.short in shared and not skill.overrides:
                why = f"a shared skill is also called {skill.short}; add `overrides: <id>` or rename it"
                yield Problem(where, why)
        for other in skill.conflicts_with:
            if other not in registry.skills:
                yield Problem(where, f"conflicts_with: no skill called {other}; fix or remove it")
        if not skill.overrides:
            continue
        if not target:
            yield Problem(where, f"overrides {skill.overrides}, which does not exist; fix or remove it")
        elif target.id == skill.id:
            yield Problem(where, "overrides itself; remove `overrides`")
        else:
            if target.overrides:
                why = f"{target.id} is already an override; override {target.overrides} instead"
                yield Problem(where, why)
            if target.policy and skill.mode == "replace":
                yield Problem(where, f"{target.id} is policy and cannot be replaced; use `mode: refine`")
            if skill.mode == "replace" and registry.is_on(skill):
                if first := replacing.get(target.id):
                    yield Problem(where, f"{first} already replaces {target.id}; disable one of them")
                replacing.setdefault(target.id, skill.id)


def _policy_rules(registry, skills: list[Skill]) -> dict[str, list[Skill]]:
    """Rule name -> the enabled policy skills that decide it."""
    rules: dict[str, list[Skill]] = {}
    for skill in skills:
        if skill.policy and skill.scope != "project" and registry.is_on(skill):
            for name in skill.rules:
                rules.setdefault(name, []).append(skill)
    return rules


def _policies(registry, skills: list[Skill]) -> Iterator[Problem]:
    for name, owners in _policy_rules(registry, skills).items():
        for owner in owners:
            for skill in skills:
                if skill.id != owner.id and registry.is_on(skill):
                    if skill.rules.get(name, owner.rules[name]) != owner.rules[name]:
                        why = f"rule {name} must stay {owner.rules[name]!r} as in {owner.id}"
                        yield Problem(skill.path, f"{why}; the policy cannot be weakened, so remove it here")


def _skills_root(registry, skill: Skill) -> Path:
    if skill.scope == "project":
        return registry.project.resolve() / PROJECT_SKILLS
    path = Path(skill.path)
    # skills/<scope>/<name>/SKILL.md, or the older skills/<name>/SKILL.md
    return (path.parents[2] if path.parents[1].name == skill.scope else path.parents[1]).resolve()


def _files(registry, skill: Skill) -> Iterator[Problem]:
    where, folder = skill.path, Path(skill.path).parent
    if not Path(skill.path).resolve().is_relative_to(_skills_root(registry, skill)):
        yield Problem(where, "SKILL.md links to a file outside the skills folder; copy it in instead")
    inside = folder.resolve()
    for ref in skill.references:
        if why := _bad_reference(folder, inside, ref.path):
            yield Problem(where, f"reference {ref.path!r} {why}")
    yield from _scripts(skill.path, folder / "scripts", inside)


def _bad_reference(folder: Path, inside: Path, name: str) -> str | None:
    parts = PurePosixPath(name.replace("\\", "/")).parts
    if _bad_pattern(name) or len(parts) < 2 or parts[0] != "references":
        return "must be a file under references/"
    path = folder / name
    if not path.resolve().is_relative_to(inside):
        return "leaves the skill's folder; copy the file into references/"
    if not path.is_file():
        return "does not exist; add the file or remove the entry"
    if path.stat().st_size >= MAX_REFERENCE_BYTES:
        return "is 60 KB or more; split it or shorten it"
    data = path.read_bytes()
    try:
        data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return "is not UTF-8 text; save it as text"
    return "is not a text file; remove it" if b"\0" in data else None


def _walk(folder: Path, inside: Path, seen: set[Path]) -> Iterator[tuple[Path, bool]]:
    """(entry, leaves the skill's folder) for every file, without following links that leave."""
    if not folder.is_dir() or folder.resolve() in seen:
        return
    seen.add(folder.resolve())
    for path in sorted(folder.iterdir()):
        if not path.resolve().is_relative_to(inside):
            yield path, True
        elif path.is_dir():
            yield from _walk(path, inside, seen)
        else:
            yield path, False


def _scripts(where: str, folder: Path, inside: Path) -> Iterator[Problem]:
    """Scripts are only read, never run."""
    if folder.exists() and not folder.resolve().is_relative_to(inside):
        yield Problem(where, "scripts/ links outside the skill's folder; remove the link")
        return
    for path, leaves in _walk(folder, inside, set()):
        name = path.relative_to(folder.parent).as_posix()
        if leaves:
            yield Problem(where, f"{name} links outside the skill's folder; remove the link")
        elif path.suffix.lower() in BINARIES:
            yield Problem(where, f"{name} is a program; skills may only hold text, so remove it")
        elif path.is_file():
            data = path.read_bytes()
            utf16 = data.startswith((b"\xff\xfe", b"\xfe\xff"))
            text = data.decode("utf-16" if utf16 else "utf-8", errors="replace")
            for what in sorted({what for pattern, what in UNSAFE if pattern.search(text)}):
                yield Problem(where, f"{name} {what}; remove that command")


def _advice(registry, skills: list[Skill]) -> Iterator[Problem]:
    def warn(where: str, message: str) -> Problem:
        return Problem(where, message, "warning")

    listed = [r for a in registry.all_agents.values() for r in (*a.required_skills, *a.skills)]
    listed += [name for s in skills for name, _ in s.needs]
    used = {s.id for ref in listed if (s := _find(registry, ref))}
    for agent in registry.all_agents.values():
        if not agent.capabilities:
            yield warn(agent.definition_path, "has no capabilities, so no work can be matched to it")
    for skill in skills:
        folder = Path(skill.path).parent
        declared = {(folder / r.path).resolve() for r in skill.references}
        for path, leaves in _walk(folder / "references", folder.resolve(), set()):
            if not leaves and path.resolve() not in declared:
                name = path.relative_to(folder).as_posix()
                yield warn(skill.path, f"{name} is not listed in references, so it is never sent")
        if skill.estimated_tokens > LARGE_BODY_TOKENS:
            yield warn(skill.path, f"about {skill.estimated_tokens} tokens; move detail to references/")
        if not (skill.capabilities or skill.policy or skill.overrides or skill.id in used):
            yield warn(skill.path, "has no capabilities and no agent lists it; only a project can ask for it")
        if skill.scope == "project" and registry.is_on(skill) and _lifts_limits(skill):
            why = "asks to lift FORGE's limits; FORGE enforces its limits in code regardless"
            yield warn(skill.path, why)


def _lifts_limits(skill: Skill) -> bool:
    text = Path(skill.path).read_text("utf-8-sig", errors="replace")
    return any(not _DENIED.search(text[max(0, m.start() - 30) : m.start()]) for m in _LIFTS.finditer(text))


# ---- the project profile


def check_project(repo: Path, cfg: ProjectConfig, registry=None) -> list[Problem]:
    where = str(repo / "forge.yaml")
    problems: list[Problem] = []

    def error(message: str) -> None:
        problems.append(Problem(where, message))

    def warn(message: str) -> None:
        problems.append(Problem(where, message, "warning"))

    for field in ("tests", "docs", "protected"):
        for pattern in getattr(cfg.paths, field):
            if _bad_pattern(pattern):
                error(f"paths.{field}: {pattern!r} must be a pattern inside the project, such as src/**")

    profile = {
        "name": [cfg.name],
        "stack": cfg.stack,
        "architecture": [cfg.architecture],
        "conventions": cfg.conventions,
        "skills": cfg.skills,
        "resolutions": [*cfg.resolutions, *cfg.resolutions.values()],
    }
    secret = {text for texts in profile.values() for text in texts if redact(text) != text}
    for field, texts in profile.items():
        if secret.intersection(texts):
            error(f"{field} seems to hold a secret; remove it, agents are sent this text")

    names: set[str] = set()
    for step in [*cfg.setup, *cfg.checks]:
        if step.name in names:
            error(f"two checks are called {step.name!r}; give each its own name")
        names.add(step.name)
        command = " ".join(step.command)
        if redact(command) != command:
            warn(f"{step.name}: the command seems to hold a secret; use an environment variable")
        elif not find_program(step.command[0], repo):
            warn(f"{step.name}: cannot find {step.command[0]!r}; install it or fix the command")

    if registry:
        _project_skills(cfg, registry, secret, error, warn)
    return problems


def _project_skills(cfg: ProjectConfig, registry, secret: set[str], error, warn) -> None:
    def usable(field: str, ref: str) -> Skill | None:
        try:
            skill = registry.skill(ref)
        except RegistryError as e:
            error(f"{field}: {e}")
            return None
        if not registry.is_on(skill):
            error(f"{field}: {skill.id} is off; turn it on or remove it")
            return None
        return skill

    for ref in cfg.skills:
        if ref not in secret:
            usable("skills", ref)
    skills = [registry.skills[i] for i in sorted(registry.skills)]
    policy = _policy_rules(registry, skills)
    declared = {name for s in skills for name in s.rules}
    for rule, ref in sorted(cfg.resolutions.items()):
        if secret.intersection((rule, ref)) or not (skill := usable(f"resolutions.{rule}", ref)):
            continue
        if rule in policy and skill.id not in {s.id for s in policy[rule]}:
            error(f"resolutions.{rule}: {policy[rule][0].id} is policy and decides this; remove the entry")
        elif rule not in declared:
            warn(f"resolutions.{rule}: no skill declares this rule; check the name")
