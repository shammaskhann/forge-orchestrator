"""What each kind of task in the graph does. `engine.py` decides when; a step only does its work and says how it ended.

A step leaves its task in `validating`. The engine then saves everything the step returns in one transaction.
"""

import json
import re
import secrets
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from . import prompts, report, templates
from .adapters.antigravity import write_context
from .contract import ErrorCategory, Handoff, TaskCheck, TaskResult
from .definitions import Agent, Work
from .envelope import handoff_from
from .execution import Blocked
from .graph import TaskNode
from .models import Design, Finding, Plan, Review, Revision, TaskStatus, Triage
from .plans import FIXERS, STEPS, WORK, fix_node, follow_up
from .projects import project_stack
from .registry import Registry
from .validate import check_acceptance, check_change, check_tests, proven_by_checks
from .workspace import git

if TYPE_CHECKING:
    from .engine import Orchestrator


@dataclass
class Done:
    """How a step ended. A step that could not do its work raises Blocked instead."""

    passed: bool = True
    summary: str = ""
    failure: str = ""  # the kind of failure when not passed
    attempt: str = ""  # the id of the attempt behind it
    engine: str = ""
    agent: str = ""
    files: list[str] = field(default_factory=list)
    checks: list[TaskCheck] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    values: dict = field(default_factory=dict)  # columns of the run to save with it
    then: list[TaskNode] = field(
        default_factory=list
    )  # the next revision of the graph, if work must be redone
    why: str = ""  # of that revision

    def result(self, run_id: str, artifacts: list[int]) -> TaskResult:
        return TaskResult(
            status="completed" if self.passed else "failed", summary=self.summary, changed_files=self.files,
            artifacts=[f"artifact:{a}" for a in artifacts], validation=self.checks, risks=self.risks,
            unresolved_questions=self.questions, engine=self.engine, run_id=self.attempt, correlation_id=run_id,
        )  # fmt: skip


class Steps:
    def __init__(self, orc: "Orchestrator"):
        self.orc, self.db = orc, orc.db

    async def do(self, run, task) -> Done:
        kind = "work" if task["kind"] in WORK else task["kind"]
        return await getattr(self, f"_{kind}")(run, task)

    # ---- FORGE's own part of a task

    def _begin(self, task) -> str:
        """Start a step that no agent does. It holds a lease like any other attempt."""
        attempt = str(uuid4())
        self.orc.state.task(task["id"], TaskStatus.RUNNING, run_uuid=attempt, reason="done by FORGE itself")
        return attempt

    def _judge(self, task, attempt: str) -> None:
        self.orc.state.task(task["id"], TaskStatus.VALIDATING, run_uuid=attempt)

    async def ask(self, run, task, name: str, prompt: str, cwd: Path, **kw):
        """Have the best agent for a planning, design, triage or review step answer."""
        orc, (needs, profile) = self.orc, STEPS[name]
        registry, stack = orc.registry_for(run), project_stack(orc.config(run), cwd)
        agent, why = orc.agent_for(registry, needs, profile, stack=stack)
        if task:
            self.db.update("tasks", task["id"], agent=agent.id, agent_reason=why)
        pack = kw.get("pack")
        work = Work(
            kind=name, capabilities=needs, text=f"{run['request']}\n{run['notes']}", stack=stack,
            files=[i.path for i in pack.relevant_files] if pack else [],
        )  # fmt: skip
        return await orc.call(run, registry, agent, prompt, cwd, work, task=task, **kw)

    def _answered(self, outcome, agent: str = "", **more) -> Done:
        return Done(attempt=str(outcome.result.run_id), engine=outcome.engine, agent=agent, **more)

    # ---- design

    async def _design(self, run, task) -> Done:
        orc = self.orc
        cwd = orc.workspace(run).ensure_main(run["base_sha"])
        plan = Plan.model_validate_json(run["plan"])
        text = "\n".join([*plan.requirements, *(t.description for t in plan.tasks)])
        pack = orc.context(run, cwd, plan.summary, text)
        prompt = prompts.design(run, pack, orc.files(cwd))
        done = await self.ask(run, task, "design", prompt, cwd, schema=Design, pack=pack)
        design: Design = done.data
        orc.artifact(run["id"], "design", "design.md", report.design_markdown(design), task)
        return self._answered(done, summary=design.overview, values={"design": design.model_dump_json()})

    # ---- building and fixing

    async def _work(self, run, task) -> Done:
        orc, run_id, key = self.orc, run["id"], task["key"]
        ws = orc.workspace(run)
        ws.ensure_main(run["base_sha"])
        cwd, sha = ws.create_task(key)
        self.db.update("tasks", task["id"], base_sha=sha)
        registry = orc.registry_for(run)
        agent, prompt, work, pack = self.task_work(run, task, cwd, registry)
        done = await orc.call(
            run, registry, agent, prompt, cwd, work, task=task, pack=pack,
            requires_changes=not self._documented(run, task, agent, ws),
            save_partial=lambda: orc.save_partial(run_id, ws, task, "rejected"),
        )  # fmt: skip
        result, engine = done.result, done.engine
        files = [f.path for f in result.changed_files]
        if files:
            ws.commit(
                cwd, agent.id, f"{task['title']}\n\nFORGE run {run_id}, task {key}, engine {engine}"
            )  # fmt: skip
            orc.artifact(run_id, "patch", f"{key}.patch", git(cwd, "diff", "--binary", sha, "HEAD"), task)
            ws.merge_task(key)
        else:
            orc.note(run_id, "task", f"{key}: the documentation was already up to date, so nothing changed")
        facts = handoff_from(objective=task["title"], changed_files=files, summary=result.summary, checks=[])
        return self._answered(
            done,
            agent.id,
            summary=result.summary,
            files=files,
            risks=facts.risks,
            questions=facts.open_questions,
        )

    def _documented(self, run, task, agent: Agent, ws) -> bool:
        """Whether another task already wrote documentation, so this one may rightly find nothing left to do."""
        if agent.writes != "docs" or task["kind"] != "build":
            return False
        docs = self.orc.config(run).paths.docs
        return bool(git(ws.main, "diff", "--name-only", run["base_sha"], "HEAD", "--", *docs).strip())

    def task_work(self, run, task, cwd: Path, registry: Registry, agent_id: str | None = None):
        """Everything about a task that goes into its prompt. It starts nothing."""
        orc = self.orc
        cfg, name = orc.config(run), agent_id or task["agent"]
        if (agent := registry.agents.get(name)) is None:
            gone = "is turned off" if name in registry.all_agents else "does not exist"
            raise Blocked(
                f"{name} {gone}. Turn it on with `forge agent enable {name}`, or add its file", "no_agent"
            )
        design = Design.model_validate_json(run["design"])
        text = task["description"] + "\n" + design.interfaces
        pack = orc.context(run, cwd, task["title"], text, design.files, json.loads(task["acceptance"]))
        writers = {a.id for a in registry.all_agents.values() if a.writes == "docs"}
        docs_task = agent.writes == "code" and task["kind"] == "build" and any(
            t.agent in writers for t in Plan.model_validate_json(run["plan"]).tasks
        )  # fmt: skip
        prompt = prompts.task(
            run, task, cfg, pack, self._handoffs(task, agent), orc.files(cwd), agent, docs_task
        )
        needs = json.loads(task["capabilities"]) or list(agent.capabilities)
        if task["kind"] == "fix" and agent.writes != "docs":
            needs = list(dict.fromkeys([*needs, "qa.failure_analysis"]))
        files = [i.path for i in pack.relevant_files] + [_path_in(f) for f in design.files]
        said = "\n".join([task["title"], text, run["request"], run["notes"]])
        work = Work(
            kind=task["kind"], capabilities=needs, text=said, files=list(dict.fromkeys(filter(None, files))),
            stack=project_stack(cfg, cwd),
        )  # fmt: skip
        return agent, prompt, work, pack

    def _handoffs(self, task, agent: Agent) -> list[Handoff]:
        """What finished tasks this one builds on left behind. The design is sent separately, in full.

        Whoever writes tests gets none: tests come from the requirements, not from what the developer says.
        """
        if agent.writes == "tests":
            return []
        rows = self.db.all(
            """SELECT t.*, (SELECT changed_files FROM agent_runs a WHERE a.task_id = t.id AND a.status = 'succeeded'
                            ORDER BY a.id DESC LIMIT 1) AS files
               FROM task_dependencies d JOIN tasks t ON t.id = d.depends_on
               WHERE d.task_id = ? AND t.status = 'succeeded' AND t.kind IN ('build', 'fix') ORDER BY t.id""",
            task["id"],
        )
        return [
            handoff_from(
                objective=t["title"], changed_files=json.loads(t["files"] or "[]"), summary=t["summary"], checks=[]
            )
            for t in rows
        ]  # fmt: skip

    # ---- the validation gate

    async def _check(self, run, task) -> Done:
        orc, run_id, cfg = self.orc, run["id"], self.orc.config(run)
        ws = orc.workspace(run)
        cwd = ws.ensure_main(run["base_sha"])
        log_dir = orc.run_dir(run_id) / f"checks-{secrets.token_hex(2)}"
        attempt = []

        def begin() -> None:
            attempt.append(self._begin(task))
            orc.note(run_id, "check", "running checks: " + ", ".join(c.name for c in cfg.checks))

        results = await orc.run_checks(run, cwd, log_dir, begin)
        ws.reset(cwd)  # a check must not change what gets delivered
        orc.stop_if_cancelled(run_id)
        self._judge(task, attempt[0])
        orc.artifact(
            run_id, "checks", "checks.json", json.dumps([asdict(r) for r in results], indent=2), task
        )
        builds = {c.name for c in cfg.setup} | {c.name for c in cfg.checks if _BUILD.search(c.name)}
        for r in results:
            orc.state.gate(
                run_id, "build" if r.name in builds else "test", r.name, r.passed, task_id=task["id"],
                run_uuid=attempt[0], detail="" if r.passed else r.detail, evidence=str(log_dir),
            )  # fmt: skip
        for gate in check_change(ws, run["base_sha"], cfg.paths, self._planned(run_id)):
            orc.state.gate(
                run_id, gate.kind, gate.name, gate.passed, task_id=task["id"], run_uuid=attempt[0], detail=gate.detail
            )  # fmt: skip
        verdicts = [TaskCheck(name=r.name, status="passed" if r.passed else "failed") for r in results]
        said = "; ".join(f"{r.name} {'passed' if r.passed else 'FAILED'}" for r in results)
        orc.note(run_id, "check", said)
        done = Done(attempt=attempt[0], summary=said, checks=verdicts)
        if not (failed := [r for r in results if not r.passed]):
            return done
        orc.need_programs(failed)
        done.passed, done.failure = False, "test_failure"
        if over := orc.over_fix_budget(run, f"checks still failing: {', '.join(r.name for r in failed)}"):
            done.summary = over
            return done
        done.then = [follow_up("triage", orc.graphs.next_number(run_id, "triage"), task["key"])]
        done.why = f"{task['key']} failed"
        return done

    def _planned(self, run_id: str) -> list[str]:
        """The files the plan said would change, or nothing if any task did not say."""
        rows = self.db.all("SELECT files FROM tasks WHERE run_id = ? AND kind = 'build'", run_id)
        files = [json.loads(r["files"]) for r in rows]
        return [f for some in files for f in some] if all(files) else []

    async def _triage(self, run, task) -> Done:
        orc, cfg = self.orc, self.orc.config(run)
        cwd = orc.workspace(run).ensure_main(run["base_sha"])
        failed = [r for r in orc.checks(run["id"]) if not r.passed]
        pack = orc.context(run, cwd, "Failed checks", "\n".join(r.detail for r in failed))
        prompt = prompts.triage(run, cfg, failed, pack)
        done = await self.ask(run, task, "triage", prompt, cwd, schema=Triage, pack=pack)
        t: Triage = done.data
        if t.environment_problem:
            raise Blocked(
                f"checks fail because of the environment, not the code: {t.cause}",
                ErrorCategory.MISSING_BINARY,
            )
        output = "\n\n".join(f"## {r.name}\n{r.detail[-3000:]}" for r in failed)
        fixes = {
            area: f"Cause: {t.cause}\n\n{text}\n\nCheck output:\n{output}"
            for area, text in {"code": t.code_instructions, "tests": t.test_instructions}.items()
            if text.strip()
        }
        if not fixes:
            raise Blocked(f"checks fail and no fix was identified: {t.cause}", "test_failure")
        return self._answered(done, summary=t.cause, **self._fixes(run, task, fixes))

    # ---- review

    async def _review(self, run, task) -> Done:
        orc, run_id = self.orc, run["id"]
        ws, cfg = orc.workspace(run), orc.config(run)
        cwd = ws.ensure_main(run["base_sha"])
        coders = {a.id for a in orc.registry.all_agents.values() if a.writes == "code"}
        authors = {
            r["engine"]
            for r in self.db.all(
                """SELECT DISTINCT a.engine, a.agent FROM agent_runs a JOIN tasks t ON t.id = a.task_id
                   WHERE a.run_id = ? AND a.status = 'succeeded' AND t.kind IN ('build', 'fix')""",
                run_id,
            )
            if r["agent"] in coders
        }
        write_context(cwd, "changes.diff", ws.diff(run["base_sha"]))
        checks = orc.checks(run_id)
        concerns = [
            f"{g['name']}: {g['detail']}"
            for g in self.db.all(
                """SELECT name, detail FROM gate_results WHERE run_id = ? AND passed IS NULL AND gate_type != 'review'
                   AND task_id = (SELECT MAX(id) FROM tasks WHERE run_id = ? AND kind = 'check'
                                  AND status = 'succeeded')""",
                run_id, run_id,
            )
        ]  # fmt: skip
        prompt = prompts.review(run, checks, concerns)
        done = await self.ask(run, task, "review", prompt, cwd, schema=Review, avoid=authors)
        review, engine = done.data, done.engine
        criteria = Plan.model_validate_json(run["plan"]).acceptance_criteria
        passed = {c.name for c in checks if c.passed}
        commands = [" ".join(c.command) for c in cfg.setup + cfg.checks if c.name in passed]
        proven = [c for c in review.criteria_not_met if proven_by_checks(c, criteria, commands)]
        review.criteria_met += proven
        review.criteria_not_met = [c for c in review.criteria_not_met if c not in proven]
        gates = [
            check_tests(checks),
            check_acceptance(criteria, review.criteria_met, review.criteria_not_met),
        ]
        independent = engine not in authors
        record = review.model_dump() | {
            "engine": engine, "independent": independent, "gates": [g.model_dump(mode="json") for g in gates],
        }  # fmt: skip
        serious = [f for f in review.findings if f.severity != "minor"]
        serious += [
            Finding(severity="major", area="code", file="-", issue=f"Not met: {c}", suggestion="Meet this criterion")
            for c in review.criteria_not_met
        ]  # fmt: skip
        attempt = str(done.result.run_id)
        orc.state.gate(
            run_id, "review", "independent review" if independent else "review by the author's engine", not serious,
            task_id=task["id"], run_uuid=attempt, detail="; ".join(f"{f.file}: {f.issue}" for f in serious),
        )  # fmt: skip
        orc.state.gate(
            run_id, "review", "acceptance", gates[1].passed, task_id=task["id"], run_uuid=attempt, detail=gates[1].detail
        )  # fmt: skip
        said = f"review by {engine}: {len(serious)} serious, {len(review.findings)} findings in all"
        orc.note(run_id, "review", said)
        end = self._answered(done, summary=review.summary, values={"review": json.dumps(record)})
        if not serious:
            return end
        end.passed, end.failure = False, "review"
        if over := orc.over_fix_budget(
            run, f"review still reports {len(serious)} serious problems: {serious[0].issue}"
        ):
            end.summary = over
            return end
        fixes: dict[str, str] = {}
        for f in serious:
            line = f"- [{f.severity}] {f.file}: {f.issue}\n  Suggestion: {f.suggestion}\n"
            fixes[f.area] = fixes.get(f.area, "An independent reviewer found:\n") + line
        more = self._fixes(run, task, fixes)
        end.values |= more["values"]
        end.then, end.why = more["then"], more["why"]
        return end

    async def _revise(self, run, task) -> Done:
        orc = self.orc
        cwd = orc.workspace(run).ensure_main(run["base_sha"])
        done = await self.ask(run, task, "revise", prompts.revise(run, orc.config(run)), cwd, schema=Revision)
        r: Revision = done.data
        fixes = {"code": r.code_instructions, "tests": r.test_instructions, "docs": r.docs_instructions}
        fixes = {area: text for area, text in fixes.items() if text.strip()}
        if not fixes:
            raise Blocked("no change was identified for your feedback; cancel this run or start a new one")
        return self._answered(
            done, summary="Changes asked for: " + ", ".join(fixes), **self._fixes(run, task, fixes)
        )

    async def _report(self, run, task) -> Done:
        orc, attempt = self.orc, self._begin(task)
        self._judge(task, attempt)
        text = report.final_markdown(self.db, run, orc.workspace(run), orc.checks(run["id"]))
        path = orc.artifact(run["id"], "report", "report.md", text, task)
        return Done(attempt=attempt, summary=f"report: {path}")

    # ---- fix rounds

    def _allowed_areas(self, run, task, areas: dict[str, str]) -> dict[str, str]:
        """A workflow that may not change code or tests keeps to that, also when something is wrong with them."""
        template = templates.of(run)
        if template is None or not (outside := [a for a in areas if a not in template.writes]):
            return areas
        if task["kind"] == "triage":
            cause = " ".join(areas[outside[0]].split())[:600]
            raise Blocked(
                f"the checks fail because of the {' and '.join(outside)}, which this workflow ({template.name}) may not "
                f"change. {cause}", "test_failure"
            )  # fmt: skip
        # A reviewer or the owner speaks about what was delivered, so whoever wrote that puts it right.
        home = next(a for a in ("docs", "tests", "code") if a in template.writes)
        kept = {a: text for a, text in areas.items() if a in template.writes}
        kept[home] = "\n".join([*filter(None, [kept.get(home)]), *(areas[a] for a in outside)])
        return kept

    def _fixer(self, run, area: str) -> str:
        """Who repairs code, tests or docs: the agent that wrote them, if only one did."""
        orc = self.orc
        rows = self.db.all("SELECT DISTINCT agent FROM tasks WHERE run_id = ? AND kind = 'build'", run["id"])
        writers = {a.id for a in orc.registry.agents.values() if a.writes == area}
        used = {r["agent"] for r in rows} & writers
        if len(used) == 1:
            return used.pop()
        needs, profile = FIXERS[area]
        stack = project_stack(orc.config(run), orc.workspace(run).main)
        return orc.agent_for(orc.registry, needs, profile, writes=area, stack=stack)[0].id

    def _fixes(self, run, task, areas: dict[str, str]) -> dict:
        """The next revision of the graph: one fix for each agent, then the checks, review and report again."""
        orc, run_id, nodes = self.orc, run["id"], []
        areas = self._allowed_areas(run, task, areas)
        first = orc.graphs.next_number(run_id, "fix")
        texts: dict[str, tuple[str, str]] = {}
        for area, text in areas.items():
            agent = self._fixer(run, area)
            texts[agent] = (texts[agent][0] + "\n" + text, area) if agent in texts else (text, area)
        for n, (agent, (text, area)) in enumerate(texts.items(), first):
            nodes.append(fix_node(n, agent, text, area, task["key"]))
        then = nodes + orc.graphs.finish(run_id, nodes)
        number = run["fix_round"] + 1
        orc.note(run_id, "fix", f"fix round {number}: {', '.join(texts)}")
        return {"then": then, "why": f"fix round {number}", "values": {"fix_round": number}}


_BUILD = re.compile(r"build|compile|lint|format|type", re.IGNORECASE)


def _path_in(text: str) -> str:
    """The path at the start of a design's file entry, such as "src/app.py: the routes"."""
    found = re.match(r"[\s`*-]*([\w./\\@+\[\]-]*[\w\]])", text)
    return found[1].replace("\\", "/") if found and re.search(r"[./\\]", found[1]) else ""
