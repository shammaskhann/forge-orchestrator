"""Measure agent matching and skill selection on curated cases, offline. No engine or model is called.

The cases in benchmark/selection.yaml say what should happen; see docs/BENCHMARK.md.
"""

import statistics
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import yaml

from . import prompts
from .compose import compose
from .config import ROOT, Settings, Strict
from .definitions import Composed, RegistryError, Selection, SkillChoice, Work, Writes
from .registry import Registry, _parse
from .select import match_agents, select_skills

CASES = ROOT / "benchmark" / "selection.yaml"
BODY = "# Task\nDo the work described above.\n"  # the same for every case, so only the choice differs
REPEATS = 5


class Case(Strict):
    id: str
    needs: list[str]
    writes: Writes | None
    agent: str
    kind: str
    text: str
    files: list[str]
    stack: list[str]
    required: list[str]
    relevant: list[str]


class _Cases(Strict):
    cases: list[Case]


@dataclass
class CaseResult:
    id: str
    expected: str
    agent: str  # empty when no agent is eligible
    selected: list[str]
    missing: list[str]  # required but not sent
    extra: list[str]  # sent but not relevant
    skill_tokens: int
    prompt_tokens: int
    all_skill_tokens: int  # the baseline: every skill sent
    all_prompt_tokens: int
    latency_ms: float
    repeatable: bool
    error: str = ""


@dataclass
class Report:
    cases: list[CaseResult]
    required: int  # skills the cases require, in total
    broken: dict[str, bool]  # broken definition -> reported as an error
    load_ms: float | None = None

    def _sum(self, field: str) -> int:
        return sum(getattr(c, field) for c in self.cases)

    @property
    def agent_accuracy(self) -> float:
        return _share(sum(c.agent == c.expected for c in self.cases), len(self.cases))

    @property
    def precision(self) -> float:
        selected = sum(len(c.selected) for c in self.cases)
        return _share(selected - sum(len(c.extra) for c in self.cases), selected)

    @property
    def recall(self) -> float:
        return _share(self.required - sum(len(c.missing) for c in self.cases), self.required)

    @property
    def skill_tokens(self) -> int:
        return self._sum("skill_tokens")

    @property
    def all_skill_tokens(self) -> int:
        return self._sum("all_skill_tokens")

    @property
    def prompt_tokens(self) -> int:
        return self._sum("prompt_tokens")

    @property
    def all_prompt_tokens(self) -> int:
        return self._sum("all_prompt_tokens")

    @property
    def repeatable(self) -> bool:
        return all(c.repeatable for c in self.cases)

    @property
    def caught(self) -> float:
        return _share(sum(self.broken.values()), len(self.broken))


def _share(part: int, whole: int) -> float:
    return part / whole if whole else 1.0


def load_cases(path: Path | None = None) -> list[Case]:
    path = path or CASES
    cases = _Cases.model_validate(yaml.safe_load(path.read_text("utf-8"))).cases
    for c in cases:
        if extra := sorted(set(c.required) - set(c.relevant)):
            raise ValueError(f"{c.id}: add {', '.join(extra)} to `relevant` in {path.name}")
    return cases


# ---- running the cases


def _choose(registry: Registry, case: Case, budget: int) -> tuple[str, Selection, Composed]:
    """Match, select and compose, as the workflow does."""
    matches = match_agents(registry, case.needs, writes=case.writes, stack=case.stack)
    if not (matches and matches[0].eligible):
        raise RegistryError(f"{case.id}: no agent is eligible")
    agent = registry.agent(matches[0].agent)
    needs = case.needs
    if case.kind == "fix" and agent.writes != "docs":  # as Orchestrator.task_work does, after matching
        needs = list(dict.fromkeys([*needs, "qa.failure_analysis"]))
    work = Work(kind=case.kind, capabilities=needs, text=case.text, files=case.files, stack=case.stack)
    selection = select_skills(registry, agent, work, budget=budget)
    composed = compose(registry, agent, selection, BODY, rules=prompts.RULES, stack=case.stack)
    return agent.id, selection, composed


def _with_skills(registry: Registry, selection: Selection, case: Case, ids: list[str]) -> Composed:
    """The same prompt with exactly these skills."""
    chosen = [
        SkillChoice(
            id=s.id, version=s.version, content_hash=s.content_hash, path=s.path, included=True,
            relation="optional", reason="baseline", estimated_tokens=s.estimated_tokens,
        )
        for s in (registry.skills[i] for i in ids)
    ]  # fmt: skip
    plain = selection.model_copy(update={"chosen": chosen, "omitted": [], "settled": {}})
    agent = registry.agent(selection.agent)
    return compose(registry, agent, plain, BODY, rules=prompts.RULES, stack=case.stack)


def _reversed(registry: Registry) -> Registry:
    """The same definitions, loaded in the opposite order."""
    skills = dict(reversed(list(registry.skills.items())))
    return Registry(
        registry.all_agents, skills, registry.capabilities, registry.problems, registry.off, registry.project
    )


def _run_case(registry: Registry, backwards: Registry, case: Case, budget: int) -> CaseResult:
    times, seen = [], set()
    try:
        for _ in range(REPEATS):
            start = time.perf_counter()
            agent, selection, composed = _choose(registry, case, budget)
            times.append((time.perf_counter() - start) * 1000)
            seen.add((selection.selection_hash, composed.context_hash))
        _, again, recomposed = _choose(backwards, case, budget)
    except RegistryError as e:
        return CaseResult(
            case.id, case.agent, "", [], sorted(case.required), [], 0, 0, 0, 0, 0.0, True, str(e)
        )
    seen.add((again.selection_hash, recomposed.context_hash))
    selected = [c.id for c in selection.chosen]
    every = sorted(i for i, s in registry.skills.items() if registry.is_on(s))
    bare = _with_skills(registry, selection, case, []).estimated_tokens
    everything = _with_skills(registry, selection, case, every).estimated_tokens
    return CaseResult(
        id=case.id,
        expected=case.agent,
        agent=agent,
        selected=selected,
        missing=sorted(set(case.required) - set(selected)),
        extra=sorted(set(selected) - set(case.relevant)),
        skill_tokens=composed.estimated_tokens - bare,
        prompt_tokens=composed.estimated_tokens,
        all_skill_tokens=everything - bare,
        all_prompt_tokens=everything,
        latency_ms=statistics.median(times),
        repeatable=len(seen) == 1,
    )


def run_selection_bench(registry: Registry, cases: list[Case], budget: int) -> Report:
    for case in cases:
        if unknown := sorted(set(case.relevant) - set(registry.skills)):
            raise ValueError(f"{case.id}: no skill called {', '.join(unknown)}; fix the case")
    backwards = _reversed(registry)
    return Report(
        cases=[_run_case(registry, backwards, case, budget) for case in cases],
        required=sum(len(c.required) for c in cases),
        broken=check_broken(),
    )


# ---- broken definitions


def _agent_yaml(**extra) -> str:
    raw = {
        "id": "dev", "name": "Dev", "department": "engineering", "profile": "review",
        "capabilities": ["backend.api"], "instructions": "Do the work.",
    } | extra  # fmt: skip
    return yaml.safe_dump(raw)


def _skill_md(skill_id: str, **extra) -> str:
    front = {"id": skill_id, "name": skill_id, "description": "A skill."} | extra
    front = {k: v for k, v in front.items() if v is not None}
    return f"---\n{yaml.safe_dump(front)}---\n- Follow the project.\n"


_AGENT = "agents/dev.yaml"
_BASE = "skills/global/base/SKILL.md"
_OTHER = "skills/global/other/SKILL.md"
_VALID = {
    "config/capabilities.yaml": yaml.safe_dump(
        {"capabilities": [{"id": "backend.api", "description": "APIs"}]}
    ),
    _AGENT: _agent_yaml(),
    _BASE: _skill_md("global.base"),
}
_POLICY = _skill_md("global.base", policy=True, rules={"secrets": "never"})
# name -> (files that differ from the valid set, words the error must contain)
BROKEN: dict[str, tuple[dict[str, str], str]] = {
    "unknown capability": ({_AGENT: _agent_yaml(capabilities=["backend.nope"])}, "unknown capability"),
    "dependency cycle": (
        {
            _BASE: _skill_md("global.base", dependencies=["global.other"]),
            _OTHER: _skill_md("global.other", dependencies=["global.base"]),
        },
        "cycle",
    ),
    "missing dependency": ({_BASE: _skill_md("global.base", dependencies=["global.gone"])}, "global.gone"),
    "unmet version": (
        {
            _BASE: _skill_md("global.base", dependencies=["global.other@^2.0"]),
            _OTHER: _skill_md("global.other"),
        },
        "needs global.other",
    ),
    "bad version": ({_BASE: _skill_md("global.base", version="1.0")}, "version"),
    "shell: true": ({_AGENT: _agent_yaml(permissions={"shell": True})}, "shell"),
    "policy replaced": (
        {_BASE: _POLICY, _OTHER: _skill_md("global.other", overrides="global.base", mode="replace")},
        "policy",
    ),
    "policy rule weakened": (
        {_BASE: _POLICY, _OTHER: _skill_md("global.other", rules={"secrets": "allowed"})},
        "weakened",
    ),
    "duplicate key": ({_AGENT: _agent_yaml() + "name: Twice\n"}, "repeated key"),
    "missing metadata": ({_BASE: _skill_md("global.base", description=None)}, "description"),
    "unknown skill on agent": ({_AGENT: _agent_yaml(skills=["global.gone"])}, "global.gone"),
    "unknown profile": ({_AGENT: _agent_yaml(profile="nope")}, "profile"),
}


def _errors(files: dict[str, str]) -> list[str]:
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text, "utf-8")
        # Default settings, so that a user's own profiles cannot change the result.
        found = Registry.load(Settings(), root=root, strict=False)
        return [p.message for p in found.errors]


def check_broken() -> dict[str, bool]:
    """Whether each broken definition is reported, for the reason it is broken."""
    if errors := _errors(_VALID):
        raise RuntimeError(f"the valid definitions the broken ones start from have errors: {errors}")
    return {
        name: any(words in e for e in _errors(_VALID | changed)) for name, (changed, words) in BROKEN.items()
    }


# ---- the report


def _load_ms(load: Callable[[], Registry]) -> float:
    times = []
    for _ in range(REPEATS):
        _parse.cache_clear()  # else every load after the first skips the parsing
        start = time.perf_counter()
        load()
        times.append((time.perf_counter() - start) * 1000)
    return statistics.median(times)


def _table(head: list[str], rows: list[list]) -> list[str]:
    lines = [head, ["---"] * len(head), *rows]
    return ["| " + " | ".join(map(str, row)) + " |" for row in lines]


def _less(used: int, baseline: int) -> str:
    return f"{used:,} of {baseline:,} ({1 - _share(used, baseline):.0%} less)"


def render(report: Report) -> str:
    latency = statistics.median(c.latency_ms for c in report.cases)
    worst = max(c.latency_ms for c in report.cases)
    rows = [
        ["Cases", len(report.cases)],
        ["Agent match accuracy", f"{report.agent_accuracy:.0%}"],
        ["Skill precision (relevant / selected)", f"{report.precision:.0%}"],
        ["Required skill recall", f"{report.recall:.0%}"],
        ["Skill tokens (est.), against every skill", _less(report.skill_tokens, report.all_skill_tokens)],
        ["Prompt tokens (est.), against every skill", _less(report.prompt_tokens, report.all_prompt_tokens)],
        ["Match, select and compose per case", f"{latency:.1f} ms median, {worst:.1f} ms worst"],
    ]
    if report.load_ms is not None:
        rows.append(["Registry.load", f"{report.load_ms:.0f} ms"])
    rows += [
        ["Repeatable", "yes" if report.repeatable else "NO"],
        ["Broken definitions reported", f"{sum(report.broken.values())} of {len(report.broken)}"],
    ]
    lines = _table(["Measure", "Result"], rows) + [""]
    lines += _table(
        ["Case", "Agent", "Skills sent", "Missing", "Not relevant", "Skill tokens"],
        [
            [
                c.id,
                c.agent if c.agent == c.expected else f"{c.agent or 'none'} (expected {c.expected})",
                ", ".join(i.split(".")[1] for i in c.selected) or "none",
                ", ".join(c.missing) or "-",
                ", ".join(c.extra) or "-",
                c.skill_tokens,
            ]
            for c in report.cases
        ],
    )
    problems = [f"- {c.id}: {c.error}" for c in report.cases if c.error]
    problems += [f"- not reported as an error: {name}" for name, ok in report.broken.items() if not ok]
    return "\n".join(lines + ([""] + problems if problems else [])) + "\n"


def main_report(settings: Settings) -> str:
    """Load the shipped definitions and the cases, run everything and return the report as markdown."""
    registry = Registry.load(settings)
    report = run_selection_bench(registry, load_cases(), settings.skill_budget_tokens)
    report.load_ms = _load_ms(lambda: Registry.load(settings))
    return render(report)
