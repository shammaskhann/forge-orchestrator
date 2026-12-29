"""The fixed benchmark: 12 small tasks on one fixture repository, judged by code only.

Tasks go through the same packager, envelope and ExecutionService as real work, so routing, gates,
retries and telemetry are what gets measured. Records live in their own database under home()/bench,
so they never mix with the metrics of real projects. See docs/BENCHMARK.md.
"""

import asyncio
import json
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, create_model, model_validator

from . import prompts
from .adapters import Adapter, all_adapters
from .compose import compose
from .config import ROOT, Paths, Settings, Strict, home
from .context import ContextPackager, references, repo_map
from .contract import ContextPack, SkillReference
from .db import DB, now
from .definitions import Agent, Composed, Work
from .envelope import Envelope, render
from .execution import Assignment, Blocked, ExecutionService, ForgeError
from .process import clean_env, run_process
from .projects import detect_stack
from .registry import Registry
from .registry_store import RegistryStore
from .router import Router
from .scheduler import ResourceGuard
from .select import select_skills
from .workspace import Workspace, git, head

BENCH_DIR = ROOT / "benchmark"
PATHS = Paths()
CHECK_SECONDS = 60
# A fixed author and date give every run the same commit of the same files.
SNAPSHOT_ENV = {
    "GIT_AUTHOR_NAME": "bench",
    "GIT_AUTHOR_EMAIL": "bench@localhost",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+0000",
    "GIT_COMMITTER_NAME": "bench",
    "GIT_COMMITTER_EMAIL": "bench@localhost",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+0000",
}
REPORTED = ("provider", "cli_report")
TOKEN_KINDS = ("input_tokens", "output_tokens", "cached_tokens")


# ---- task definitions


class Field_(Strict):
    type: Literal["str", "int", "list"]
    criterion: int
    expected: str | int | list[str]


class Section(Strict):
    heading: str
    criterion: int


class Fact(Strict):
    pattern: str
    criterion: int
    section: str | None = None  # search only under this heading


class Docs(Strict):
    file: str
    sections: list[Section]
    facts: list[Fact]


class Mutant(Strict):
    criterion: int
    old: str
    new: str


class Rubric(Strict):
    file: str  # the test file the agent must write
    module: str  # the file the mutants change
    correct_criterion: int
    mutants: list[Mutant]


class Task(Strict):
    id: str
    category: Literal["analysis", "change", "docs", "tests", "debugging"]
    agent: str
    title: str
    objective: str
    acceptance: list[str]
    answer: dict[str, Field_] | None = None
    hidden: str | None = None  # a unittest file in benchmark/hidden
    docs: Docs | None = None
    rubric: Rubric | None = None

    @model_validator(mode="after")
    def _one_check(self):
        if sum(x is not None for x in (self.answer, self.hidden, self.docs, self.rubric)) != 1:
            raise ValueError(f"{self.id}: exactly one of answer, hidden, docs or rubric")
        return self


def load_tasks(folder: Path = BENCH_DIR) -> list[Task]:
    raw = yaml.safe_load((folder / "tasks.yaml").read_text("utf-8"))
    return [Task.model_validate(t) for t in raw["tasks"]]


class _Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")


def answer_schema(task: Task) -> type[BaseModel] | None:
    """Field names and types only: the expected values never leave this process."""
    if task.answer is None:
        return None
    types = {"str": str, "int": int, "list": list[str]}
    name = "".join(part.title() for part in task.id.split("-"))
    fields = {key: (types[f.type], ...) for key, f in task.answer.items()}
    return create_model(name, __base__=_Answer, **fields)


# ---- the prompt


def build_prompt(
    registry: Registry, agent: Agent, task: Task, pack: ContextPack, files: str, stack: list[str], budget: int
) -> Composed:
    scope, allowed, output = {
        "code": (f"Do not change tests ({', '.join(PATHS.tests)}).", [], ""),
        "tests": ("Change only test files.", PATHS.tests, ""),
        "docs": ("Change only documentation.", PATHS.docs, ""),
    }.get(agent.writes, ("Read only: change no files.", [], "Answer with one structured object."))
    envelope = Envelope(
        title=task.title,
        objective=task.objective.strip(),
        scope=[scope],
        non_goals=["Work that nobody asked for."],
        acceptance=task.acceptance,
        constraints=["Python 3.12 standard library only. Do not add packages or edit configuration."],
        allowed_paths=allowed,
        commands=[],
        context=pack,
        extra=f"## Files in the repository\n{files}",
        output=output or "Make the change in the files now. Then finish with a short report of what changed.",
    )
    needs = [*agent.capabilities, *(["qa.failure_analysis"] if task.category == "debugging" else [])]
    text = "\n".join([task.title, task.objective, *task.acceptance])
    work = Work(
        kind=task.category,
        capabilities=needs,
        text=text,
        files=[i.path for i in pack.relevant_files],
        stack=stack,
    )
    chosen = select_skills(registry, agent, work, budget=budget)
    return compose(registry, agent, chosen, render(envelope), rules=prompts.RULES, pack=pack)


def repair_text(prompt: str, task: Task, failed: list[int], previous: str) -> str:
    """Only the stated criteria that were not met: never the hidden check or the expected answer."""
    unmet = "\n".join(f"- {task.acceptance[n - 1]}" for n in failed)
    before = f"\nYour previous answer: {previous}" if previous else "\nYour earlier changes are still here."
    return (
        f"{prompt}\n# A check failed\nAn automatic check found these acceptance criteria not met:\n{unmet}\n"
        f"{before}\nThis is the only chance to correct it.\n"
    )


# ---- checks


@dataclass
class Verdict:
    failed: list[int] = field(default_factory=list)  # criterion numbers, from 1
    note: str = ""
    score: float | None = None  # the share of mutants caught, for test-writing tasks

    @property
    def passed(self) -> bool:
        return not self.failed


def _every(task: Task, note: str) -> Verdict:
    return Verdict(list(range(1, len(task.acceptance) + 1)), note)


def _norm(value):
    if isinstance(value, list):
        return sorted({_norm(v) for v in value})
    if isinstance(value, str):
        return value.strip().replace("\\", "/").removeprefix("./").removesuffix("()").casefold()
    return value


def check_answer(task: Task, data: dict) -> Verdict:
    wrong = [k for k, f in task.answer.items() if _norm(data.get(k)) != _norm(f.expected)]
    failed = sorted({task.answer[k].criterion for k in wrong})
    return Verdict(failed, f"wrong fields: {', '.join(wrong)}" if wrong else "")


def _section(text: str, heading: str) -> str | None:
    """The text under one heading, up to the next heading of level 1 or 2."""
    start = re.search(rf"^#{{1,6}}[ \t]*{re.escape(heading)}[ \t]*$", text, re.M | re.I)
    if not start:
        return None
    rest = text[start.end() :]
    end = re.search(r"^#{1,2}[ \t]", rest, re.M)
    return rest[: end.start()] if end else rest


def check_docs(task: Task, cwd: Path) -> Verdict:
    path = cwd / task.docs.file
    if not path.is_file():
        return _every(task, f"{task.docs.file} is missing")
    raw = path.read_text("utf-8", errors="replace")
    failed, notes = set(), []
    for s in task.docs.sections:
        if not (_section(raw, s.heading) or "").strip():
            failed.add(s.criterion)
            notes.append(f"section {s.heading}")
    for fact in task.docs.facts:
        text = _section(raw, fact.section) or "" if fact.section else raw
        # Emphasis marks and thousands separators must not decide the result.
        text = re.sub(r"(?<=\d),(?=\d{3})", "", re.sub(r"[*`]", "", text))
        if not re.search(fact.pattern, text, re.I):
            failed.add(fact.criterion)
            notes.append(f"fact {fact.pattern}")
    return Verdict(sorted(failed), "missing: " + ", ".join(notes) if notes else "")


_SKIP = shutil.ignore_patterns(".git", "__pycache__", "*.pyc", ".forge-context")


async def _unittest(folder: Path, logs: Path, name: str, *args: str) -> tuple[bool, str]:
    """Run tests an agent's code can influence, in their own process with a time limit."""
    argv = [sys.executable, "-B", "-m", "unittest", *args]
    proc = await run_process(argv, folder, logs, name=name, timeout=CHECK_SECONDS)
    # Exit 0 alone is not enough: code under test could end the process before any test ran.
    ran = re.search(r"^Ran [1-9]\d* tests?", proc.stderr, re.M) and re.search(r"^OK", proc.stderr, re.M)
    return proc.exit_code == 0 and not proc.timed_out and bool(ran), proc.stderr


async def check_hidden(task: Task, cwd: Path, work: Path) -> Verdict:
    copy = work / "copy"
    shutil.copytree(cwd, copy, ignore=_SKIP)
    shutil.copytree(BENCH_DIR / "repo" / "tests", copy / "tests", ignore=_SKIP, dirs_exist_ok=True)
    shutil.copy(BENCH_DIR / "hidden" / task.hidden, copy / "hidden_check.py")
    failed, notes = set(), []
    good, output = await _unittest(copy, work, "hidden", "hidden_check")
    if not good:
        found = {int(n) for n in re.findall(r"^(?:FAIL|ERROR): test_c(\d+)_", output, re.M)}
        failed |= found or set(_every(task, "").failed)
        notes.append("hidden checks failed" if found else "the code could not be run")
    existing, _ = await _unittest(
        copy, work, "existing", "discover", "-s", "tests", "-p", "check_*.py", "-t", "."
    )
    if not existing:
        failed.add(len(task.acceptance))  # by convention the last criterion
        notes.append("existing tests failed")
    return Verdict(sorted(failed), ", ".join(notes))


async def check_rubric(task: Task, cwd: Path, work: Path) -> Verdict:
    """The tests must pass on the real code and fail on every seeded mutant of it."""
    rubric = task.rubric
    if not (cwd / rubric.file).is_file():
        return _every(task, f"{rubric.file} is missing")
    copy = work / "copy"
    shutil.copytree(BENCH_DIR / "repo", copy, ignore=_SKIP)
    shutil.copytree(cwd / "tests", copy / "tests", ignore=_SKIP, dirs_exist_ok=True)
    target = rubric.file.removesuffix(".py").replace("/", ".")
    if not (await _unittest(copy, work, "correct", target))[0]:
        return _every(task, "the tests do not pass on the correct code")
    original = (copy / rubric.module).read_text("utf-8")
    survived = []
    for number, mutant in enumerate(rubric.mutants, 1):
        if original.count(mutant.old) != 1:
            raise ForgeError(f"{task.id}: mutant {number} no longer matches {rubric.module}")
        (copy / rubric.module).write_text(original.replace(mutant.old, mutant.new), "utf-8")
        if (await _unittest(copy, work, f"mutant-{number}", target))[0]:
            survived.append(mutant.criterion)
    caught = len(rubric.mutants) - len(survived)
    return Verdict(
        sorted(set(survived)),
        f"caught {caught} of {len(rubric.mutants)} mutants",
        caught / len(rubric.mutants),
    )


async def check(task: Task, cwd: Path, data: dict | None, work: Path) -> Verdict:
    work.mkdir(parents=True, exist_ok=True)
    if task.answer is not None:
        return check_answer(task, data or {})
    if task.docs is not None:
        return check_docs(task, cwd)
    return await (check_hidden if task.hidden else check_rubric)(task, cwd, work)


# ---- results


@dataclass
class Attempt:
    engine: str
    stage: str  # "bench" for the first pass, "repair" for the one repair
    succeeded: bool
    error: str | None
    usage: dict
    context_tokens: int | None


@dataclass
class TaskResult:
    id: str
    category: str
    agent: str
    status: str = "blocked"  # accepted, rejected, blocked, error or skipped
    first_pass: bool = False
    repaired: bool = False  # the one repair was asked for
    engine: str | None = None  # the engine of the last attempt
    seconds: float = 0
    detail: str = ""
    score: float | None = None
    attempts: list[Attempt] = field(default_factory=list)

    @property
    def accepted(self) -> bool:
        return self.status == "accepted"


@dataclass
class Report:
    stamp: str
    folder: Path  # the benchmark's database, patches and check logs
    out: Path  # where report.json and report.md are written
    forced_engine: str | None
    tasks: list[TaskResult] = field(default_factory=list)
    not_run: list[str] = field(default_factory=list)
    interrupted: bool = False

    @property
    def summary(self) -> dict:
        done = [t for t in self.tasks if t.status != "skipped"]
        categories = sorted({t.category for t in done})
        return {
            "overall": summarize(done),
            "engines": _by_engine(done),
            "categories": {c: summarize([t for t in done if t.category == c]) for c in categories},
        }

    def write(self) -> None:
        self.out.mkdir(parents=True, exist_ok=True)
        data = asdict(self) | {
            "folder": str(self.folder),
            "out": str(self.out),
            "summary": self.summary,
            "human_correction_rate": None,  # nothing here can measure it
        }
        (self.out / "report.json").write_text(json.dumps(data, indent=2), "utf-8")
        (self.out / "report.md").write_text(markdown(self), "utf-8")


def _ratio(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def _tokens(attempts: list[Attempt], accepted: int) -> dict:
    """Only counts a provider or CLI reported. Unknown is never taken as zero."""
    out = {"sources": sorted({a.usage.get("usage_source", "unavailable") for a in attempts})}
    for kind in TOKEN_KINDS:
        values = [
            a.usage[kind]
            for a in attempts
            if a.usage.get("usage_source") in REPORTED and a.usage.get(kind) is not None
        ]
        total = sum(values) if values else None
        out[kind] = {
            "total": total,
            "unreported": len(attempts) - len(values),  # if above 0, total is a lower bound
            "per_accepted_task": total / accepted if total is not None and accepted else None,
        }
    return out


def _quota(attempts: list[Attempt]) -> dict:
    """The share of each plan window as the provider last reported it. Shares are not added up."""
    seen: dict[str, list[float]] = {}
    for a in attempts:
        for window, share in (a.usage.get("quota") or {}).items():
            seen.setdefault(window, []).append(share)
    return {w: {"first": v[0], "last": v[-1], "max": max(v)} for w, v in seen.items()}


def _rates(tasks: list[TaskResult]) -> dict:
    estimates = [a.context_tokens for t in tasks for a in t.attempts if a.context_tokens is not None]
    return {
        "tasks": len(tasks),
        "first_pass_accepted": sum(t.first_pass for t in tasks),
        "final_accepted": sum(t.accepted for t in tasks),
        "first_pass_acceptance": _ratio(sum(t.first_pass for t in tasks), len(tasks)),
        "final_acceptance": _ratio(sum(t.accepted for t in tasks), len(tasks)),
        "retry_ratio": _ratio(sum(len(t.attempts) > 1 for t in tasks), len(tasks)),
        "repairs": sum(t.repaired for t in tasks),
        "attempts": sum(len(t.attempts) for t in tasks),
        "estimated_context_tokens": sum(estimates) if estimates else None,
        "wall_seconds": round(sum(t.seconds for t in tasks), 1),
    }


def _by_engine(tasks: list[TaskResult]) -> dict:
    """Tasks count for the engine that made the last attempt; tokens for the engine that used them."""
    names = sorted({a.engine for t in tasks for a in t.attempts})
    out = {}
    for name in names:
        mine = [t for t in tasks if t.engine == name]
        attempts = [a for t in tasks for a in t.attempts if a.engine == name]
        out[name] = _rates(mine) | {
            "attempts": len(attempts),
            "tokens": _tokens(attempts, sum(t.accepted for t in mine)),
            "quota_share": _quota(attempts),
        }
    return out


def summarize(tasks: list[TaskResult]) -> dict:
    """Tokens appear only per engine: the engines do not count them in the same way."""
    return _rates(tasks) | {"engines": {n: v["tokens"] for n, v in _by_engine(tasks).items()}}


# ---- the Markdown report


def _show(value) -> str:
    if value is None:
        return "unknown"
    return f"{value:,.0f}" if isinstance(value, float | int) else str(value)


def _percent(value: float | None) -> str:
    return "-" if value is None else f"{value:.0%}"


def _table(header: list[str], rows: list[list]) -> str:
    lines = [header, ["---"] * len(header), *rows]
    return "\n".join("| " + " | ".join(str(c).replace("|", "/") for c in line) + " |" for line in lines)


def _rate_row(name: str, r: dict) -> list:
    return [
        name,
        r["tasks"],
        _percent(r["first_pass_acceptance"]),
        _percent(r["final_acceptance"]),
        _percent(r["retry_ratio"]),
        _show(r["estimated_context_tokens"]),
        f"{r['wall_seconds']:.0f}",
    ]


RATE_HEADER = ["", "Tasks", "First pass", "Final", "Retried", "Context tokens (est.)", "Seconds"]


def _token_rows(engines: dict) -> list[list]:
    rows = []
    for name, data in engines.items():
        for kind in TOKEN_KINDS:
            t = data["tokens"][kind]
            rows.append(
                [name, kind.removesuffix("_tokens"), _show(t["total"]), _show(t["per_accepted_task"]),
                 t["unreported"], ", ".join(data["tokens"]["sources"])]
            )  # fmt: skip
    return rows


def markdown(report: Report) -> str:
    s = report.summary
    title = f"# Benchmark {report.stamp}\n\nEngine: {report.forced_engine or 'routing profiles'}."
    if report.interrupted:
        title += f" **Interrupted**: not run: {', '.join(report.not_run)}."
    rows = [_rate_row("all", s["overall"])]
    rows += [_rate_row(name, data) for name, data in s["categories"].items()]
    engines = [_rate_row(name, data) for name, data in s["engines"].items()]
    quota = [
        [name, window, f"{q['first']:.0%}", f"{q['last']:.0%}"]
        for name, data in s["engines"].items()
        for window, q in data["quota_share"].items()
    ]
    tasks = [
        [t.id, t.agent, t.engine or "-", t.status, "yes" if t.first_pass else "no", len(t.attempts),
         f"{t.seconds:.0f}", t.detail[:160]]
        for t in report.tasks
    ]  # fmt: skip
    parts = [
        title,
        "Human correction rate: not measured automatically (left blank).",
        "## By category\n\n" + _table(RATE_HEADER, rows),
        "## By engine\n\n" + _table(RATE_HEADER, engines),
        "## Reported tokens\n\nPer engine only; do not add or compare them as equivalent. A total with "
        "unreported attempts is a lower bound.\n\n"
        + _table(
            ["Engine", "Kind", "Total", "Per accepted task", "Unreported", "Source"],
            _token_rows(s["engines"]),
        ),
        "## Quota share\n\n"
        + (
            _table(["Engine", "Window", "First", "Last"], quota)
            if quota
            else "No engine reported a quota share."
        ),
        "## Tasks\n\n"
        + _table(["Task", "Agent", "Engine", "Result", "First pass", "Attempts", "Seconds", "Detail"], tasks),
    ]
    return "\n\n".join(parts) + "\n"


# ---- running


def make_snapshot(dest: Path) -> str:
    """A fresh repository of the fixture, the same commit on every machine. Returns its sha."""
    source = BENCH_DIR / "repo"
    for path in sorted(source.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            target = dest / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            # FORGE's own checkout may have converted the line endings.
            target.write_bytes(path.read_bytes().replace(b"\r\n", b"\n"))
    git(dest, "init", "-q", "-b", "main")
    git(dest, "config", "core.autocrlf", "false")
    git(dest, "add", "-A")
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", "commit", "-qm", "fixture"],
        cwd=dest,
        env=clean_env(SNAPSHOT_ENV),
        check=True,
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return head(dest)


def _discard(path: Path) -> None:
    def writable(function, name, _error):  # git marks its objects read-only on Windows
        Path(name).chmod(stat.S_IWRITE)
        function(name)

    if path.exists():
        shutil.rmtree(path, onexc=writable)


class _Bench:
    def __init__(self, settings, adapters, engine: str | None, say, report: Report):
        self.settings, self.engine, self.say, self.report = settings, engine, say, report
        self.db = DB(report.folder / "bench.db")
        self.run_id = f"bench-{report.stamp}"  # also the folder of the logs under home()/runs
        self.registry, self.store = Registry.load(settings), RegistryStore(self.db)
        self.agents = self.registry.agents
        self.store.sync(self.registry)
        router = Router(self.db, adapters, settings.quota_cooldown_minutes)
        self.adapters = adapters
        self.service = ExecutionService(self.db, settings, router, ResourceGuard(settings))
        self._register()

    def _register(self) -> None:
        """Telemetry rows belong to a workflow run, so the bench records itself as one."""
        project = self.db.insert(
            "projects", name="bench", path=str(self.report.folder), config="{}", created_at=now()
        )
        self.db.insert(
            "workflow_runs", id=self.run_id, project_id=project, request="benchmark", stage="bench",
            status="running", base_sha="", config="{}", created_at=now(), updated_at=now(),
        )  # fmt: skip

    async def run(self, tasks: list[Task]) -> None:
        for number, task in enumerate(tasks, 1):
            self.say(f"[{number}/{len(tasks)}] {task.id}")
            result = await self._task(task)
            self.report.tasks.append(result)
            self.report.not_run.remove(task.id)
            self.report.write()
            self.say(f"  {result.status}: {result.detail}" if result.detail else f"  {result.status}")

    async def _task(self, task: Task) -> TaskResult:
        agent = self.agents[task.agent]
        result = TaskResult(task.id, task.category, task.agent)
        if self.engine:
            if agent.writes and not self.adapters[self.engine].can_write:
                result.status = "skipped"
                result.detail = f"{self.engine} is read-only and this task writes files"
                return result
            agent = agent.model_copy(update={"engines": [self.engine]})
        started = time.monotonic()
        last = self.db.one("SELECT COALESCE(MAX(id), 0) AS id FROM agent_runs")["id"]
        repo = self.report.folder / "repos" / task.id
        workspace = Workspace(repo, self.report.folder / "wt", task.id)
        try:
            cwd = workspace.ensure_main(make_snapshot(repo))
            try:
                await self._solve(task, agent, workspace, cwd, result)
            finally:
                workspace.save_patch(cwd, self.report.folder / "patches" / f"{task.id}.patch")
        except Blocked as error:
            result.status, result.detail = "blocked", str(error)
        except Exception as error:  # one broken task must not lose the others
            result.status, result.detail = "error", f"{type(error).__name__}: {error}"
        finally:
            result.seconds = round(time.monotonic() - started, 1)
            result.attempts = self._attempts(last)
            if result.attempts:
                result.engine = result.attempts[-1].engine
            _discard(workspace.root)
            _discard(repo)
        return result

    async def _solve(self, task, agent, workspace, cwd, result: TaskResult) -> None:
        pack = ContextPackager(cwd, self.settings.context_budget_tokens, PATHS).pack(
            task_summary=task.title, acceptance=task.acceptance, hints=[], text=task.objective
        )
        schema = answer_schema(task)
        composed = build_prompt(
            self.registry,
            agent,
            task,
            pack,
            repo_map(cwd),
            detect_stack(cwd),
            self.settings.skill_budget_tokens,
        )
        prompt = composed.prompt
        context_id = self.store.record_context(composed, run_id=self.run_id, stage="bench", task_id=task.id)
        skills = [e for e in composed.entries if e.item_type == "skill" and e.included]
        work = Assignment(
            workflow_run_id=self.run_id, project_id="bench", stage="bench", task_id=task.id, agent=agent,
            prompt=prompt, workspace=workspace, cwd=cwd, paths=PATHS, schema=schema,
            context_refs=references(pack), context_tokens=pack.estimated_tokens, composed=composed, context_id=context_id,
            skill_refs=[SkillReference(name=s.item_id, version=s.version, content_hash=s.content_hash) for s in skills],
        )  # fmt: skip
        data = await self._execute(work)
        verdict = await check(task, cwd, data, self.report.folder / "checks" / task.id / "first")
        result.first_pass = verdict.passed
        if not verdict.passed:
            result.repaired, result.detail = True, verdict.note
            work.stage = "repair"
            previous = json.dumps(data, ensure_ascii=False) if data is not None else ""
            work.composed = None  # the repair prompt is not the recorded one
            work.prompt = repair_text(prompt, task, verdict.failed, previous)
            data = await self._execute(work)
            verdict = await check(task, cwd, data, self.report.folder / "checks" / task.id / "repair")
        result.status = "accepted" if verdict.passed else "rejected"
        result.detail, result.score = verdict.note, verdict.score

    async def _execute(self, work: Assignment) -> dict | None:
        outcome = await self.service.run(
            work, cancelled=lambda: False, note=lambda kind, message: self.say(f"  {message}")
        )
        return outcome.data.model_dump() if outcome.data is not None else None

    def _attempts(self, after: int) -> list[Attempt]:
        return [
            Attempt(
                r["engine"],
                r["stage"],
                r["status"] == "succeeded",
                r["error_kind"],
                json.loads(r["usage"] or "{}"),
                r["context_tokens"],
            )
            for r in self.db.all("SELECT * FROM agent_runs WHERE id > ? ORDER BY id", after)
        ]


def _choose(tasks: list[Task], only: list[str] | None) -> list[Task]:
    if only is None:
        return tasks
    if unknown := set(only) - {t.id for t in tasks}:
        raise ForgeError(f"no benchmark task called {', '.join(sorted(unknown))}")
    return [t for t in tasks if t.id in only]


async def _run(bench: _Bench, tasks: list[Task]) -> None:
    try:
        await bench.run(tasks)
    finally:
        for adapter in bench.adapters.values():
            await adapter.close()


def run_bench(
    settings: Settings,
    *,
    adapters: dict[str, Adapter] | None = None,
    only: list[str] | None = None,
    engine: str | None = None,
    say: Callable[[str], None] = print,
    out: Path | None = None,
) -> Report:
    """Run the benchmark and write report.json and report.md into `out` (by default its own folder).

    `engine` makes every task use that engine alone. Ctrl+C returns a partial report.
    """
    adapters = adapters or all_adapters(settings)
    if engine and engine not in adapters:
        raise ForgeError(f"no engine called {engine}; choose from {', '.join(adapters)}")
    tasks = _choose(load_tasks(), only)
    stamp = f"{datetime.now():%y%m%d-%H%M%S}-{secrets.token_hex(2)}"
    folder = home() / "bench" / stamp
    report = Report(stamp, folder, Path(out) if out else folder, engine, not_run=[t.id for t in tasks])
    bench = _Bench(settings, adapters, engine, say, report)
    try:
        asyncio.run(_run(bench, tasks))
    except (KeyboardInterrupt, asyncio.CancelledError):
        report.interrupted = True
        say("interrupted; writing what was measured")
    finally:
        bench.db.close()
    report.write()
    say(f"report: {report.out / 'report.md'}")
    return report
