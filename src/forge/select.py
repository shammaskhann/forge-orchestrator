"""Choose an agent for some work, and the skills to send with it. Code only: no model has a say.

Only metadata is read here, never a skill's instructions. Every list is sorted, so the same definitions and the
same work always give the same answer.
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

from .config import ProjectConfig
from .definitions import Agent, AgentMatch, RegistryError, Selection, Skill, SkillChoice, Work
from .registry import Registry

_NOT_A_LANGUAGE = {"docker", "sql"}  # a project with only these has not shown its stack yet
_RANK = {"required": 0, "default": 1, "optional": 2}

# ---- agents


def match_agents(
    registry: Registry,
    needs: list[str],
    *,
    writes: str | None = "any",
    stack: Sequence[str] = (),
    usable: Callable[[Agent], str | None] | None = None,
) -> list[AgentMatch]:
    """Every agent, best first. `writes` is "any", None for read-only work, "code", "tests" or "docs"."""
    needs = list(dict.fromkeys(needs))
    if unknown := sorted(set(needs) - set(registry.capabilities)):
        raise RegistryError(
            f"unknown capability {', '.join(unknown)}; use one of {', '.join(sorted(registry.capabilities))}"
        )
    ranked = []
    for agent in registry.all_agents.values():
        met = {n: how for n in needs if (how := registry.meets(agent.capabilities, n))}
        exact = sum(how == "exact" for how in met.values())
        against = _against(registry, agent, needs, met, writes, stack, usable)
        position = sum(agent.capabilities.index(n if how == "exact" else how) for n, how in met.items())
        order = (bool(against), -len(met) if against else 0, -exact, position, agent.id)
        match = AgentMatch(
            agent=agent.id,
            eligible=not against,
            exact=exact,
            compatible=len(met) - exact,
            reason="; ".join(against) or _offers(met),
        )
        ranked.append((order, match))
    return [match for _, match in sorted(ranked, key=lambda pair: pair[0])]


def _against(registry, agent, needs, met, writes, stack, usable) -> list[str]:
    found = []
    if not registry.is_on(agent):
        found.append("turned off")
    if missing := [n for n in needs if n not in met]:
        found.append(f"does not offer {', '.join(missing)}")
    if writes != "any" and agent.writes != writes:
        found.append(f"writes {agent.writes or 'nothing'}, not {writes or 'nothing (read-only work)'}")
    if agent.project_types and stack and not _overlap(agent.project_types, stack):
        found.append(f"made for {', '.join(agent.project_types)} projects only")
    if usable and (why := usable(agent)):
        found.append(why)
    return found


def _offers(met: dict[str, str]) -> str:
    if not met:
        return "no particular capability is needed"
    direct = [n for n, how in met.items() if how == "exact"]
    through: dict[str, list[str]] = {}
    for need, how in met.items():
        if how != "exact":
            through.setdefault(how, []).append(need)
    parts = (
        [f"offers {', '.join(n for n in direct if n not in through)}"] if set(direct) - set(through) else []
    )
    parts += [f"offers {how}, which also covers {', '.join(n)}" for how, n in through.items()]
    return "; ".join(parts)


def pick_agent(registry: Registry, needs: list[str], **same) -> tuple[Agent, AgentMatch]:
    matches = match_agents(registry, needs, **same)
    if matches and matches[0].eligible:
        return registry.all_agents[matches[0].agent], matches[0]
    near = [m for m in matches if m.exact or m.compatible] or matches
    listed = "; ".join(f"{m.agent}: {m.reason}" for m in near) or "there are no agents"
    raise RegistryError(
        f"no agent can do work needing {', '.join(needs) or 'nothing in particular'} ({listed}). "
        "Turn one on, fix its engines, or add an agent that offers this."
    )


def _overlap(one: Sequence[str], other: Sequence[str]) -> bool:
    return bool({x.lower() for x in one} & {x.lower() for x in other})


# ---- skills


@dataclass
class _Root:
    """A skill that is wanted in its own right, and why."""

    id: str
    relation: str
    reason: str
    order: tuple


@dataclass
class _Unit:
    """A root with everything that has to come with it: all of it is sent, or none of it."""

    members: list[str] = field(default_factory=list)  # in prompt order
    notes: dict[str, tuple[str, str]] = field(default_factory=dict)  # id -> (relation, reason)
    replaced: dict[str, str] = field(default_factory=dict)  # base -> what stands in for it


class _Off(Exception):
    def __init__(self, skill_id: str):
        self.id = skill_id


class _Choice:
    def __init__(self, registry: Registry, agent: Agent, work: Work, project: ProjectConfig | None):
        self.registry, self.agent, self.work, self.project = registry, agent, work, project
        self.skills = dict(sorted(registry.skills.items()))
        self.needs = list(work.capabilities or agent.capabilities)
        self.stack = [s for s in work.stack if s.lower() not in _NOT_A_LANGUAGE]
        self.listed = [registry.skill(ref).id for ref in agent.skills]
        self.roots: dict[str, _Root] = {}
        self._find_roots()
        self.explicit = {i for i, r in self.roots.items() if r.relation == "required"}

    # -- which skills are wanted

    def _want(self, skill_id: str, relation: str, reason: str, order: tuple) -> None:
        self.roots.setdefault(skill_id, _Root(skill_id, relation, reason, (_RANK[relation], *order)))

    def _find_roots(self) -> None:
        agent, registry = self.agent, self.registry
        for n, ref in enumerate(agent.required_skills):
            self._want(registry.skill(ref).id, "required", f"{agent.id} always needs it", (0, n))
        for i, skill in self.skills.items():
            covers = i in self.listed or (
                agent.writes == "code" and (not skill.capabilities or self._met(skill))
            )
            if skill.policy and registry.is_on(skill) and covers:
                self._want(i, "required", "policy for every agent that writes code", (1, i))
        for i in self.skills:
            if re.search(rf"(?<![\w.-]){re.escape(i)}(?!\.?[\w-])", self.work.text):
                self._want(i, "required", "named in the task", (2, i))
        for n, ref in enumerate(self.project.skills if self.project else []):
            skill = registry.skill(ref)
            if not skill.capabilities or self._met(skill):
                self._want(skill.id, "required", "the project asks for it", (3, n))
        for n, i in enumerate(self.listed):
            skill = self.skills[i]
            if not skill.overrides and not self._unfit(skill, "default"):
                unsure = skill.project_types and not self.stack and not self._file_match(skill)
                covers = f" that covers {', '.join(self._met(skill))}" if skill.capabilities else ""
                fits = [t for t in skill.project_types if t in self.stack]
                note = "; the project's stack is not known yet" if unsure else ""
                note = f"; fits {', '.join(fits)}" if fits else note
                self._want(i, "default", f"a skill of {agent.id}{covers}{note}", (0, n))
        for i, skill in self.skills.items():
            met = self._met(skill)
            if met and self._in_scope(skill) and not skill.overrides and not self._unfit(skill, "optional"):
                reason = f"covers {', '.join(met)}, which this work needs"
                self._want(i, "optional", reason, (0, -len(met), i))

    def _met(self, skill: Skill) -> list[str]:
        return [n for n in self.needs if self.registry.meets(skill.capabilities, n)]

    def _in_scope(self, skill: Skill) -> bool:
        return skill.scope in ("global", "project", self.agent.department)

    def _file_match(self, skill: Skill) -> bool:
        return any(fnmatchcase(f.lower(), p.lower()) for f in self.work.files for p in skill.paths)

    def _wrong_stack(self, skill: Skill, relation: str) -> str | None:
        types, stack = skill.project_types, self.stack
        if not types or _overlap(types, stack) or self._file_match(skill):
            return None
        if stack:
            return f"for {', '.join(types)} projects; this one is {', '.join(stack)}"
        if relation == "default":
            return None
        return f"for {', '.join(types)} projects, and the project's stack is not known yet"

    def _unfit(self, skill: Skill, relation: str) -> str | None:
        if skill.capabilities and not self._met(skill):
            return f"covers {', '.join(skill.capabilities)}, which this work does not need"
        return self._wrong_stack(skill, relation)

    # -- what comes with them

    def _overriding(self, base: str) -> list[Skill]:
        """Department ones first, so that the project's have the last word."""
        scopes = [self.agent.department, "project"]
        found = [
            s
            for s in self.skills.values()
            if s.overrides == base
            and s.scope in scopes
            and self.registry.is_on(s)
            and not self._wrong_stack(s, "default")
        ]
        return sorted(found, key=lambda s: (scopes.index(s.scope), s.id))

    def unit(self, root: _Root) -> _Unit:
        unit = _Unit()
        self._add(unit, root.id, root.relation, root.reason, set())
        return unit

    def _add(self, unit: _Unit, skill_id: str, relation: str, reason: str, above: set[str]) -> None:
        if skill_id in above or skill_id in unit.members:
            return
        skill = self.skills[skill_id]
        if not self.registry.is_on(skill):
            raise _Off(skill_id)
        above = above | {skill_id}
        if skill.overrides and skill.mode == "refine" and skill_id in self.explicit:
            self._add(unit, skill.overrides, "required", f"needed by {skill_id}", above)
            if skill_id in unit.members:
                return
        overrides = self._overriding(skill_id)
        replacing = [s for s in overrides if s.mode == "replace"]
        if replacing:
            winner = replacing[-1]
            if skill.policy:
                raise RegistryError(
                    f"{winner.id} would replace the policy skill {skill_id}; use `mode: refine` instead"
                )
            unit.replaced |= {s.id: winner.id for s in [skill, *replacing[:-1]]}
            self._add(unit, winner.id, relation, f"replaces {skill_id}; {reason}", above)
        else:
            for dependency, _ in skill.needs:
                needed = self.registry.skill(dependency).id
                self._add(unit, needed, "required", f"needed by {skill_id}", above)
            unit.members.append(skill_id)
            unit.notes[skill_id] = (relation, reason)
        for s in overrides:
            if s.mode == "refine":
                self._add(unit, s.id, relation, f"adds to {skill_id}", above - {skill_id})

    # -- where they disagree

    def settle(self, members: list[str], optional: set[str]) -> tuple[dict[str, str], str | None, str | None]:
        """(rule -> skill to follow, the problem, the optional skill that could be left out to solve it)."""
        chosen = [self.skills[i] for i in members]
        settled: dict[str, str] = {}
        for rule in sorted({r for s in chosen for r in s.rules}):
            holders = [s for s in chosen if rule in s.rules]
            if len({s.rules[rule] for s in holders}) < 2:
                continue
            winner, problem, loser = self._rule(rule, holders, optional)
            if problem:
                return settled, problem, loser
            settled[rule] = winner
        for a in chosen:
            for b in chosen:
                declared = b.id in a.conflicts_with
                if declared and not any(a.rules[r] != b.rules[r] for r in a.rules.keys() & b.rules.keys()):
                    loser = next((s.id for s in (b, a) if s.id in optional), None)
                    return settled, f"{a.id} and {b.id} conflict; turn one of them off", loser
        return settled, None, None

    def _rule(self, rule: str, holders: list[Skill], optional: set[str]):
        names = ", ".join(s.id for s in holders)
        if policies := [s for s in holders if s.policy]:
            against = [s for s in holders if s.rules[rule] != policies[0].rules[rule]]
            loser = next((s.id for s in reversed(against) if s.id in optional), None)
            text = (
                f"{against[0].id} contradicts the policy skill {policies[0].id} on rule `{rule}`; "
                "change or turn off the one that is not a policy"
            )
            return None, text, loser
        overridden = {s.overrides for s in holders if s.overrides}
        standing = [s for s in holders if s.id not in overridden]
        if len({s.rules[rule] for s in standing}) == 1:
            return next((s.id for s in reversed(standing) if s.overrides), standing[-1].id), None, None
        if ref := (self.project.resolutions.get(rule) if self.project else None):
            winner = self.registry.skill(ref).id
            if winner in [s.id for s in holders]:
                return winner, None, None
        firm = [s for s in standing if s.id not in optional] or standing[:1]
        loser = next(
            (s.id for s in reversed(standing) if s.id in optional and s.rules[rule] != firm[0].rules[rule]),
            None,
        )
        text = (
            f"{names} disagree on rule `{rule}`; "
            f"add `resolutions: {{{rule}: skill}}` to forge.yaml to say which one to follow"
        )
        return None, text, loser


def select_skills(
    registry: Registry,
    agent: Agent,
    work: Work,
    *,
    project: ProjectConfig | None = None,
    budget: int,
) -> Selection:
    choice = _Choice(registry, agent, work, project)
    chosen: dict[str, tuple[str, str]] = {}  # in prompt order
    left_out: dict[str, tuple[str, str]] = {}
    replaced: dict[str, str] = {}
    optional: set[str] = set()
    used = 0

    for root in sorted(choice.roots.values(), key=lambda r: r.order):
        if root.id in chosen:
            continue
        try:
            unit = choice.unit(root)
        except _Off as off:
            why = "turned off" if off.id == root.id else f"needs {off.id}, which is turned off"
            if root.relation == "required":
                raise RegistryError(
                    f"{root.id} is required ({root.reason}) but {why}; turn {off.id} on"
                ) from None
            left_out[root.id] = (root.relation, why)
            continue
        new = [i for i in unit.members if i not in chosen]
        cost = sum(choice.skills[i].estimated_tokens for i in new)
        if root.relation == "optional":
            _, problem, loser = choice.settle([*chosen, *new], optional | set(new))
            if problem and loser in new:
                left_out[root.id] = (root.relation, f"left out: {problem}")
                continue
        if root.relation != "required" and used + cost > budget:
            why = f"over the skill budget ({used} of {budget} tokens used)"
            left_out[root.id] = (root.relation, why)
            for i in new:
                left_out.setdefault(i, ("optional", f"only needed by {root.id}, which is {why}"))
            continue
        used += cost
        replaced |= unit.replaced
        if root.relation == "optional":
            optional.update(new)
        for i in unit.members:
            note = unit.notes[i]
            # Something needed by another skill is required, whatever it was wanted as by itself.
            if i not in chosen or (note[0] == "required" and chosen[i][0] != "required"):
                chosen[i] = note

    if used > budget:
        raise RegistryError(
            f"the required skills ({', '.join(chosen)}) need {used} tokens, over the budget of {budget}; "
            "raise skill_budget_tokens or shorten them"
        )
    settled, problem, _ = choice.settle(list(chosen), optional)
    if problem:
        raise RegistryError(problem)

    references, used = _references(choice, list(chosen), budget, used)

    def entry(skill: Skill, included: bool, relation: str, reason: str) -> SkillChoice:
        files, tokens, notes = references.get(skill.id, ([], 0, []))
        return SkillChoice(
            id=skill.id,
            version=skill.version,
            content_hash=skill.content_hash,
            path=skill.path,
            included=included,
            relation=relation,
            reason="; ".join([reason, *notes]),
            estimated_tokens=skill.estimated_tokens + tokens,
            references=files,
        )

    omitted = []
    for i, skill in choice.skills.items():
        if i in chosen:
            continue
        unasked = "default" if i in choice.listed else "optional"
        relation = choice.roots[i].relation if i in choice.roots else unasked
        if i in replaced:
            found = (relation, f"replaced by {replaced[i]}")
        else:
            found = left_out.get(i) or (relation, _why_not(choice, skill, chosen))
        omitted.append(entry(skill, False, *found))

    return Selection(
        agent=agent.id,
        agent_version=agent.version,
        agent_hash=agent.content_hash,
        capabilities=choice.needs,
        chosen=[entry(choice.skills[i], True, *note) for i, note in chosen.items()],
        omitted=omitted,
        settled=settled,
        estimated_tokens=used,
    )


def _why_not(choice: _Choice, skill: Skill, chosen: dict) -> str:
    """The reason for a skill that nothing asked for."""
    if not choice.registry.is_on(skill):
        return "turned off"
    if base := skill.overrides:
        if base in chosen:
            return f"overrides {base}, but not for {choice.agent.id} or this stack"
        verb = "adds to" if skill.mode == "refine" else "replaces"
        return f"{verb} {base}, which is not used here"
    listed = skill.id in choice.listed
    if why := choice._unfit(skill, "default" if listed else "optional"):
        return why
    if skill.policy:
        return f"policy for agents that write code, and {choice.agent.id} does not"
    if not skill.capabilities:
        return "declares no capabilities, so it is only used when asked for"
    return f"for the {skill.scope} department, and {choice.agent.id} does not list it"


def _references(choice: _Choice, chosen: list[str], budget: int, used: int):
    """For each skill: the files the work mentions, their tokens, and what to say about them."""
    text, found = choice.work.text, {}

    def mentioned(term: str) -> bool:
        if re.search(rf"(?<!\w){re.escape(term)}(?!\w)", text, re.I):
            return True
        return any(fnmatchcase(f.lower(), term.lower()) for f in choice.work.files)

    for i in chosen:
        skill = choice.skills[i]
        files, tokens, notes = [], 0, []
        for ref in skill.references:
            if not any(map(mentioned, ref.when)):
                continue
            try:
                cost = ((Path(skill.path).parent / ref.path).stat().st_size + 3) // 4
            except OSError as e:
                raise RegistryError(f"{skill.id}: cannot read {ref.path} ({e.strerror}); restore it") from e
            if used + cost > budget:
                notes.append(f"{ref.path} left out, over the skill budget")
                continue
            used += cost
            tokens += cost
            files.append(ref.path)
            notes.append(f"with {ref.path}, which the work mentions")
        if notes:
            found[i] = (files, tokens, notes)
    return found, used
