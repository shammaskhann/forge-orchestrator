"""The benchmark's checkers against reference and wrong solutions, and a whole run with the scripted engine."""

import asyncio
import json

import pytest

from forge import bench
from forge.adapters.fake import Fake
from forge.config import Settings
from forge.context import ContextPackager, repo_map
from forge.registry import Registry, load_agents

TASKS = {t.id: t for t in bench.load_tasks()}


def source(path: str) -> str:
    return (bench.BENCH_DIR / "repo" / path).read_text("utf-8")


def edit(path: str, *pairs: tuple[str, str]) -> dict[str, str]:
    text = source(path)
    for old, new in pairs:
        assert text.count(old) == 1, (path, old)
        text = text.replace(old, new)
    return {path: text}


# ---- reference solutions and plausible wrong ones. Never copied into a worktree by the benchmark.

ANSWERS = {
    "analysis-imports": {
        "modules": ["shelf/cli.py", "shelf\\catalog.py", "./shelf/loans.py", "shelf/storage.py"]
    },
    "analysis-rules": {
        "loan_days": 14, "free_late_days": 2, "max_loans": 3, "daily_fee_cents": 25, "max_fee_cents": 1000,
        "defined_in": "shelf/config.py",
    },
    "analysis-trace": {
        "fee_function": "shelf.fees.late_fee()", "save_function": "shelf.storage.save", "error_exit_code": 2,
    },
}  # fmt: skip
WRONG_ANSWERS = {
    "analysis-imports": {"modules": ["shelf/catalog.py", "shelf/loans.py", "shelf/storage.py"]},
    "analysis-rules": ANSWERS["analysis-rules"] | {"free_late_days": 3},
    "analysis-trace": ANSWERS["analysis-trace"] | {"fee_function": "shelf.loans.LoanDesk.give_back"},
}

BY_AUTHOR = """
    def by_author(self, author: str) -> list[Book]:
        wanted = author.strip().casefold()
        found = [b for b in self.library.books.values() if b.author.strip().casefold() == wanted]
        return sorted(found, key=lambda b: b.title.casefold())
"""
RENEW = """    def renew(self, isbn: str, today: date) -> Loan:
        loan = self.active(isbn)
        if loan is None or today > loan.due_on or loan.renewals:
            raise LoanError(f"{isbn} cannot be renewed")
        loan.due_on += timedelta(days=config.LOAN_DAYS)
        loan.renewals = 1
        return loan

    def overdue("""
OVERDUE = """        elif args.command == "overdue":
            late = [((args.today - x.due_on).days, x.isbn, x.member_id) for x in desk.overdue(args.today)]
            for days, isbn, member in sorted(late, key=lambda row: (-row[0], row[1])):
                print(isbn, member, days)
        else:
"""


def renew(save: bool = True) -> dict[str, str]:
    files = edit(
        "shelf/models.py", ("returned_on: date | None = None", "returned_on: date | None = None\n    renewals: int = 0")
    ) | edit("shelf/loans.py", ("    def overdue(", RENEW))  # fmt: skip
    if save:
        files |= edit(
            "shelf/storage.py",
            ('"isbn": x.isbn,', '"isbn": x.isbn,\n                "renewals": x.renewals,'),
            ('_day(x.get("returned")),', '_day(x.get("returned_on")),\n                x.get("renewals", 0),'),
        )  # fmt: skip
    return files


def overdue(order: str = OVERDUE) -> dict[str, str]:
    return edit(
        "shelf/cli.py",
        ('    for command in (checkout, back, report):',
         '    late = commands.add_parser("overdue")\n    for command in (checkout, back, report, late):'),
        ("        else:\n", order),
    )  # fmt: skip


FEES_DOC = """# Fees

## Loan period
A loan lasts **14 days**.

## Late fees
Up to 2 days late is free. After that every late day is charged, those 2 days included:
25 cents a day, at most 1,000 cents.

## Examples
Seven days late costs 175 cents.
"""
CLI_DOC = """# Command line

## Commands
- `python -m shelf.cli add <isbn> <title> <author>`
- `python -m shelf.cli join <member_id> <name>`
- `python -m shelf.cli checkout <isbn> <member_id>`
- `python -m shelf.cli return <isbn>`
- `python -m shelf.cli report`

## Data file
`shelf.json`, unless `SHELF_DATA` names another.

## Exit codes
0 on success, 2 when the request cannot be carried out.
"""

ISBN_TESTS = """import unittest

from shelf.isbn import normalize


class T(unittest.TestCase):
    def test_hyphens(self):
        self.assertEqual(normalize("978-0-306-40615-7"), "9780306406157")

    def test_spaces(self):
        self.assertEqual(normalize("978 0 306 40615 7"), "9780306406157")

    def test_check_digit(self):
        with self.assertRaises(ValueError):
            normalize("9780306406158")

    def test_fourteen(self):
        with self.assertRaises(ValueError):
            normalize("97803064061570")
"""
HOLD_TESTS = """import unittest

from shelf.holds import HoldQueue


class T(unittest.TestCase):
    def test_queue(self):
        q = HoldQueue()
        self.assertEqual((q.add("b", "x"), q.add("b", "y")), (1, 2))
        self.assertEqual((q.position("b", "x"), q.position("b", "y")), (1, 2))
        with self.assertRaises(ValueError):
            q.add("b", "x")
        self.assertEqual([q.next_for("b"), q.next_for("b"), q.next_for("b")], ["x", "y", None])

    def test_cancel(self):
        q = HoldQueue()
        q.add("b", "x")
        q.cancel("b", "x")
        self.assertIsNone(q.position("b", "x"))
"""

LIMIT_FIX = edit(
    "shelf/loans.py",
    ("if x.member_id == member_id]", "if x.member_id == member_id and x.returned_on is None]"),
)
SOLUTIONS = {
    "change-by-author": edit("shelf/catalog.py", ("    def search(", BY_AUTHOR.lstrip("\n") + "\n    def search(")),
    "change-renew": renew(),
    "change-overdue": overdue(),
    "docs-fees": {"docs/FEES.md": FEES_DOC},
    "docs-cli": {"docs/CLI.md": CLI_DOC},
    "tests-isbn": {"tests/check_isbn.py": ISBN_TESTS},
    "tests-holds": {"tests/check_holds.py": HOLD_TESTS},
    "debug-returns": edit("shelf/storage.py", ('x.get("returned")', 'x.get("returned_on")')),
    "debug-limit": LIMIT_FIX,
}  # fmt: skip
WRONG = {
    # substring match instead of the whole name
    "change-by-author": {
        "shelf/catalog.py": SOLUTIONS["change-by-author"]["shelf/catalog.py"].replace(
            "b.author.strip().casefold() == wanted", "wanted in b.author.casefold()"
        )
    },
    "change-renew": renew(save=False),
    "change-overdue": overdue(OVERDUE.replace("(-row[0], row[1])", "row[1]")),
    "docs-fees": {"docs/FEES.md": FEES_DOC.replace("2 days", "3 days")},
    "docs-cli": {"docs/CLI.md": CLI_DOC.replace("2 when", "1 when")},
    "tests-isbn": {"tests/check_isbn.py": ISBN_TESTS.split("    def test_fourteen")[0]},
    "tests-holds": {"tests/check_holds.py": HOLD_TESTS.split("    def test_cancel")[0]},
    # turns every loan into a returned one, or back into an active one
    "debug-returns": edit("shelf/storage.py", ('_day(x.get("returned")),', '_day(x["due_on"]),')),
    "debug-limit": edit("shelf/loans.py", ("if len(mine) >= config.MAX_LOANS:", "if False:")),
}


def apply(folder, files: dict[str, str]) -> None:
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, "utf-8")


def verdict(tmp_path, task_id: str, files: dict[str, str] | None = None, data: dict | None = None):
    cwd = tmp_path / "w"
    bench.make_snapshot(cwd)
    apply(cwd, files or {})
    return asyncio.run(bench.check(TASKS[task_id], cwd, data, tmp_path / "work"))


def test_the_twelve_tasks():
    kinds = [t.category for t in TASKS.values()]
    counts = {"analysis": 3, "change": 3, "docs": 2, "tests": 2, "debugging": 2}
    assert {k: kinds.count(k) for k in set(kinds)} == counts
    assert set(TASKS) == set(ANSWERS) | set(SOLUTIONS)
    for task in TASKS.values():
        assert task.agent in load_agents(Settings())
        if task.hidden:  # a failing existing suite is reported against this one
            assert task.acceptance[-1] == "The existing tests keep passing."


def test_every_run_sees_the_same_commit(tmp_path):
    assert bench.make_snapshot(tmp_path / "a") == bench.make_snapshot(tmp_path / "b")


@pytest.mark.parametrize("task_id", ANSWERS)
def test_answers(tmp_path, task_id):
    task = TASKS[task_id]
    assert bench.check_answer(task, ANSWERS[task_id]).passed
    assert not bench.check_answer(task, WRONG_ANSWERS[task_id]).passed
    assert not bench.check_answer(task, {}).passed


@pytest.mark.parametrize("task_id", SOLUTIONS)
def test_reference_is_accepted(tmp_path, task_id):
    found = verdict(tmp_path, task_id, SOLUTIONS[task_id])
    assert found.passed, found


@pytest.mark.parametrize("task_id", SOLUTIONS)
def test_untouched_repository_is_rejected(tmp_path, task_id):
    assert not verdict(tmp_path, task_id).passed


@pytest.mark.parametrize("task_id", SOLUTIONS)
def test_plausible_wrong_answer_is_rejected(tmp_path, task_id):
    found = verdict(tmp_path, task_id, WRONG[task_id])
    assert not found.passed, found


def test_a_hidden_test_cannot_be_dodged_by_exiting(tmp_path):
    quit_early = {"shelf/__init__.py": "import os\n\nos._exit(0)\n"}
    assert not verdict(tmp_path, "debug-limit", quit_early).passed


def test_hidden_material_stays_out_of_prompt_and_worktree(tmp_path):
    cwd = tmp_path / "w"
    bench.make_snapshot(cwd)
    present = {p.relative_to(cwd).as_posix() for p in cwd.rglob("*") if p.is_file() and ".git" not in p.parts}
    fixture = bench.BENCH_DIR / "repo"
    assert present == {
        p.relative_to(fixture).as_posix() for p in fixture.rglob("*") if p.is_file() and p.suffix != ".pyc"
    }
    visible = "".join((cwd / p).read_text("utf-8") for p in present)
    registry = Registry.load(Settings())
    for task in TASKS.values():
        pack = ContextPackager(cwd, 8000, bench.PATHS).pack(
            task_summary=task.title, acceptance=task.acceptance, hints=[], text=task.objective
        )
        prompt = bench.build_prompt(
            registry, registry.agent(task.agent), task, pack, repo_map(cwd), ["python"], 2000
        ).prompt
        assert "hidden_check" not in prompt and "test_c" not in prompt and "tasks.yaml" not in prompt
        if task.hidden:
            lines = (bench.BENCH_DIR / "hidden" / task.hidden).read_text("utf-8").splitlines()
            secret = [x.strip() for x in lines if len(x.strip()) > 30 and x.strip() not in visible]
            assert secret and not [x for x in secret if x in prompt]
        if task.answer:
            schema = json.dumps(bench.answer_schema(task).model_json_schema())
            assert "shelf.fees.late_fee" not in prompt + schema


# ---- whole runs


@pytest.fixture
def forge_home(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_HOME", str(tmp_path / "h"))
    (tmp_path / "h" / "fake").mkdir(parents=True)
    return tmp_path / "h"


def run(forge_home, scripts: dict, **kw):
    for engine, steps in scripts.items():
        (forge_home / "fake" / f"{engine}.json").write_text(json.dumps(steps), "utf-8")
    settings = Settings(min_free_mb=0, memory_poll_seconds=0.05)
    names = {"claude": True, "opencode": True, "antigravity": False}
    adapters = {n: Fake(settings, n, w) for n, w in names.items()}
    return bench.run_bench(settings, adapters=adapters, say=lambda message: None, **kw)


USAGE = {"input_tokens": 100, "output_tokens": 10}
SIGNED_OUT = {"error": "authentication failed: please log in"}


def test_repair_and_blocked(forge_home, tmp_path):
    wrong, right = {"write": WRONG["debug-limit"], "usage": USAGE}, {"write": LIMIT_FIX}
    scripts = {
        "claude": {"cto": [{"data": ANSWERS["analysis-rules"], "usage": USAGE}], "backend-dev": [SIGNED_OUT, wrong, right]},
        "opencode": {"backend-dev": [SIGNED_OUT]},
        "antigravity": {"cto": [SIGNED_OUT]},
    }  # fmt: skip
    report = run(forge_home, scripts, only=["analysis-rules", "change-by-author", "debug-limit"],
                 out=tmp_path / "out")  # fmt: skip
    rules, blocked, limit = report.tasks
    assert (rules.status, rules.first_pass, rules.repaired) == ("accepted", True, False)
    assert blocked.status == "blocked" and len(blocked.attempts) == 2
    assert (limit.status, limit.first_pass, limit.repaired) == ("accepted", False, True)
    assert [a.stage for a in limit.attempts] == ["bench", "repair"]

    overall = report.summary["overall"]
    assert overall["first_pass_acceptance"] == pytest.approx(1 / 3)
    assert overall["final_acceptance"] == pytest.approx(2 / 3)
    claude = report.summary["engines"]["claude"]["tokens"]["input_tokens"]
    # claude: the answer, the refusal, the wrong fix and the repair; two of them reported usage
    assert claude == {"total": 200, "unreported": 2, "per_accepted_task": 100}

    log = [json.loads(x) for x in (forge_home / "fake/log.jsonl").read_text("utf-8").splitlines()]
    repair = [x["prompt"] for x in log if "# A check failed" in x["prompt"]]
    assert repair and TASKS["debug-limit"].acceptance[0] in repair[0] and "test_c" not in repair[0]
    saved = json.loads((tmp_path / "out/report.json").read_text("utf-8"))
    assert saved["human_correction_rate"] is None and not saved["interrupted"]
    assert "Human correction rate" in (tmp_path / "out/report.md").read_text("utf-8")
    assert not (report.folder / "repos" / "debug-limit").exists()
    assert (report.folder / "patches" / "debug-limit.patch").read_text("utf-8")
    assert (forge_home / "runs" / f"bench-{report.stamp}").is_dir()
    assert not (forge_home / "forge.db").exists()


def test_forced_read_only_engine_skips_writing_tasks(forge_home):
    scripts = {"antigravity": {"architect": [{"data": ANSWERS["analysis-trace"]}]}}
    report = run(forge_home, scripts, only=["analysis-trace", "docs-fees"], engine="antigravity")
    assert [t.status for t in report.tasks] == ["accepted", "skipped"]
    assert report.summary["overall"]["tasks"] == 1
    tokens = report.summary["engines"]["antigravity"]["tokens"]["input_tokens"]
    assert tokens == {"total": None, "unreported": 1, "per_accepted_task": None}


def test_interrupt_leaves_a_partial_report(forge_home, monkeypatch):
    real = bench.check

    async def interrupted(task, *args):
        if task.id == "analysis-rules":
            raise KeyboardInterrupt
        return await real(task, *args)

    monkeypatch.setattr(bench, "check", interrupted)
    scripts = {
        "claude": {
            "architect": [{"data": ANSWERS["analysis-imports"]}],
            "cto": [{"data": {**ANSWERS["analysis-rules"]}}],
        }
    }
    report = run(forge_home, scripts, only=["analysis-imports", "analysis-rules"])
    assert report.interrupted and report.not_run == ["analysis-rules"]
    assert [t.status for t in report.tasks] == ["accepted"]
    assert "Interrupted" in (report.out / "report.md").read_text("utf-8")


def test_unknown_names_are_refused(forge_home):
    with pytest.raises(bench.ForgeError):
        run(forge_home, {}, only=["nope"])
    with pytest.raises(bench.ForgeError):
        run(forge_home, {}, engine="nope")
