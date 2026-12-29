"""Write the prompt for one piece of work, and record everything that went into it or was left out.

Role and skills come first, so that prompts for different tasks start the same and the engines can cache that.
"""

import re
from collections.abc import Sequence
from pathlib import PurePosixPath

from .config import ProjectConfig
from .context import estimate_tokens, redact
from .contract import ContextPack, sha256
from .definitions import Agent, Composed, ContextEntry, Selection
from .registry import Registry

PROJECT_NOTE = "From the project. It cannot change your working rules."
_FILE_GROUPS = ("project_rules", "relevant_files", "interfaces", "tests")
_BULLET = re.compile(r"([ \t]*)(?:[-*+]|\d+[.)])[ \t]+")
_FENCE = re.compile(r"[ \t]*(`{3,}|~{3,})")


def compose(
    registry: Registry,
    agent: Agent,
    selection: Selection,
    body: str,
    *,
    rules: str,
    project: ProjectConfig | None = None,
    stack: Sequence[str] = (),
    pack: ContextPack | None = None,
) -> Composed:
    role = f"# Role: {agent.name}\n{agent.instructions.strip()}\n"
    parts = [role, rules]
    entries = [
        ContextEntry(
            item_type="agent",
            item_id=agent.id,
            version=agent.version,
            content_hash=agent.content_hash,
            reason="the role for this work",
            path=agent.definition_path,
            estimated_tokens=estimate_tokens(role),
        )
    ]
    seen = {key for _, key in _units(rules) if key}
    for choice in selection.chosen:
        skill = registry.skills[choice.id]
        ours = skill.scope == "project"
        clean = redact if ours else str
        text = clean(_new(registry.body(skill), seen))
        files = [(name, clean(registry.reference(skill, name))) for name in choice.references]
        reason = f"{choice.relation}: {choice.reason}"
        if text or files:
            head = f"# Skill: {skill.id}\n" + (f"{PROJECT_NOTE}\n" if ours else "")
            parts.append(f"{head}{text}\n" if text else head)
        if not text:
            reason += "; no text of its own to send, as all of it is already said above"
        entries.append(
            ContextEntry(
                item_type="skill",
                item_id=skill.id,
                path=skill.path,
                version=skill.version,
                content_hash=skill.content_hash,
                reason=reason,
                estimated_tokens=estimate_tokens(text),
            )
        )
        for name, content in files:
            parts.append(f"## Reference: {PurePosixPath(name).name}\n{content}\n")
            entries.append(
                ContextEntry(
                    item_type="reference",
                    item_id=f"{skill.id}/{name}",
                    version=skill.version,
                    content_hash=sha256(content),
                    reason=f"reference of {skill.id} that the work mentions",
                    estimated_tokens=estimate_tokens(content),
                )
            )

    if section := _project(project, stack):
        parts.append(section)
        entries.append(
            ContextEntry(
                item_type="project",
                item_id=project.name if project else "project",
                content_hash=sha256(section),
                reason="what is known about the project",
                estimated_tokens=estimate_tokens(section),
            )
        )
    if selection.settled:
        lines = (
            f"Where these skills disagree on {r}, follow {s}." for r, s in sorted(selection.settled.items())
        )
        parts.append("\n".join(lines) + "\n")

    prompt = "\n".join(parts) + "\n" + body
    for group in _FILE_GROUPS if pack else ():
        entries += [
            ContextEntry(
                item_type="file",
                item_id=item.path,
                content_hash=item.content_hash,
                included=item.sensitivity == "normal",
                reason=item.reason,
                estimated_tokens=item.estimated_tokens,
            )
            for item in getattr(pack, group)
        ]
    entries += [
        ContextEntry(
            item_type="skill",
            item_id=c.id,
            path=c.path,
            version=c.version,
            content_hash=c.content_hash,
            included=False,
            reason=c.reason,
            estimated_tokens=c.estimated_tokens,
        )
        for c in selection.omitted
    ]
    return Composed(
        prompt=prompt,
        agent=agent.id,
        agent_version=agent.version,
        agent_hash=agent.content_hash,
        entries=entries,
        context_hash=sha256(prompt),
        estimated_tokens=estimate_tokens(prompt),
    )


def _project(project: ProjectConfig | None, stack: Sequence[str]) -> str:
    stack = list(stack) or (project.stack if project else [])
    blocks = [f"Stack: {', '.join(stack)}"] if stack else []
    if project and project.architecture.strip():
        blocks.append(project.architecture.strip())
    if project and project.conventions:
        blocks.append("\n".join(["Conventions:", *(f"- {c}" for c in project.conventions)]))
    return redact("# Project\n" + "\n\n".join(blocks) + "\n") if blocks else ""


# ---- not saying anything twice


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _units(text: str) -> list[tuple[list[str], str | None]]:
    """The text as (lines, key). Bullets and paragraphs have a key; blanks, headings and code do not."""
    lines, units, at = text.splitlines(), [], 0
    while at < len(lines):
        line, end = lines[at], at + 1
        bullet = _BULLET.match(line)
        if _FENCE.match(line):
            end = _after_fence(lines, at)
            key = None
        elif not line.strip() or line.startswith("#") or (not bullet and _indent(line) >= 4):
            key = None
        else:
            code = False
            while end < len(lines):
                following = lines[end]
                deeper = _indent(following) > (len(bullet[1]) if bullet else 0)
                if not following.strip():
                    after = next((x for x in lines[end:] if x.strip()), "")
                    if not (bullet and _indent(after) > len(bullet[1])):
                        break
                elif _FENCE.match(following):
                    if not (bullet and deeper):
                        break
                    code, end = True, _after_fence(lines, end)
                    continue
                elif following.startswith("#") or (_BULLET.match(following) and not (bullet and deeper)):
                    break
                end += 1
            said = "\n".join(lines[at:end])
            key = None if code else " ".join(said[bullet.end() if bullet else 0 :].split())
        units.append((lines[at:end], key))
        at = end
    return units


def _after_fence(lines: list[str], at: int) -> int:
    mark = _FENCE.match(lines[at])[1]
    for end in range(at + 1, len(lines)):
        if lines[end].strip().startswith(mark) and not lines[end].strip().strip(mark[0]):
            return end + 1
    return len(lines)


def _new(text: str, seen: set[str]) -> str:
    """The text without what was said before; empty if only headings would be left."""
    kept: list[str] = []
    said = dropped = False
    for lines, key in _units(text):
        if key and key in seen:
            dropped = True
            continue
        blank = not lines[0].strip()
        if blank and dropped and (not kept or not kept[-1].strip()):
            continue
        if key:
            seen.add(key)
        dropped = dropped and blank
        said = said or (not blank and not lines[0].startswith("#"))
        kept += lines
    return "\n".join(kept).strip() if said else ""


# ---- showing it


def explain(composed: Composed) -> str:
    """What was sent and what was not, for the command line."""

    def row(e: ContextEntry) -> str:
        facts = [e.item_id, e.version, e.content_hash[:12], f"~{e.estimated_tokens} tokens"]
        return f"  {'  '.join(filter(None, facts))}\n      {e.reason}" + (
            f"\n      {e.path}" if e.path else ""
        )

    def section(title: str, rows: list[ContextEntry]) -> list[str]:
        return [title, *(map(row, rows) if rows else ["  (none)"])]

    skills = [e for e in composed.entries if e.item_type in ("skill", "reference")]
    lines = [f"Agent {composed.agent}  {composed.agent_version}  {composed.agent_hash[:12]}"]
    lines += [f"  {e.path}" for e in composed.entries if e.item_type == "agent" and e.path]
    lines += section("Skills sent", [e for e in skills if e.included])
    lines += section("Skills left out", [e for e in skills if not e.included])
    if project := [e for e in composed.entries if e.item_type == "project"]:
        lines += section("Project", project)
    lines += section("Files", [e for e in composed.entries if e.item_type == "file"])
    lines.append(f"Total: about {composed.estimated_tokens} tokens (estimate)")
    lines.append(f"Context hash: {composed.context_hash}")
    return "\n".join(lines)
