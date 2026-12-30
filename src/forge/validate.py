"""Gates G1 to G6: plain code that decides whether an attempt's claims hold. No model is asked.

Every gate errs towards passing when unsure, because a false alarm costs a whole retry.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ValidationError

from .checks import CheckResult
from .config import Paths
from .context import redact
from .contract import ChangedFile, ErrorCategory, ExecutionResult, Gate, GateResult, ResultStatus
from .graph import overlap
from .workspace import PROTECTED, Workspace, git, matches, violations

# An empty file of one of these kinds is not work. Other kinds (.gitkeep, py.typed) are often empty on purpose.
MUST_HAVE_CONTENT = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".kt", ".go", ".rs", ".c", ".cpp", ".cs", ".rb", ".php",
    ".dart", ".sh", ".sql", ".html", ".css", ".md", ".json", ".yaml", ".yml", ".toml",
}  # fmt: skip
MAY_BE_EMPTY = {"__init__.py"}
DOCS = {".md", ".txt", ".rst"}
SMALL = 4000  # only a short file can be nothing but placeholders
# A comment that stands in for code the agent left out, which destroys that code.
ELIDED = re.compile(
    r"""^\s*(\#|//|/\*|<!--|--|\{/\*)\s*
        (?P<dots>\.\.\.|…)?\s*(the\s+)?
        (rest\s+of\s+(the\s+|this\s+)?(code|file|class|function|implementation)|existing\s+code|previous\s+code)
        (\s+(is\s+|remains\s+|stays\s+)?(?P<same>unchanged|the\s+same))?
        \s*(?P<more>\.\.\.|…)?\s*(\*/\}|\*/|-->)?\s*$""",
    re.IGNORECASE | re.VERBOSE | re.MULTILINE,
)
COMMENT_MARKS = re.compile(r"^\s*(\#+|//|/\*|<!--|--|\*|\{/\*)?\s*|\s*(\*/\}|\*/|-->)?\s*$")
FILLER = re.compile(
    r"((todo|fixme|tbd)\b\s*(:.*)?|\.\.\.|…|placeholder|implement me|your code here|code goes here"
    r"|rest of (the )?(code|file) (is )?unchanged)?",
    re.IGNORECASE,
)


def _passed(gate: Gate, detail: str = "") -> GateResult:
    return GateResult(gate=gate, passed=True, detail=detail)


def _failed(gate: Gate, category: ErrorCategory, detail: str) -> GateResult:
    return GateResult(gate=gate, passed=False, detail=detail, category=category)


def check_process(result: ExecutionResult) -> GateResult:
    """G1. The status decides: a process stopped after answering may still have a bad exit code."""
    if result.ok and result.error is None:
        return _passed(Gate.PROCESS)
    category = {
        ResultStatus.TIMED_OUT: ErrorCategory.TIMEOUT,
        ResultStatus.CANCELLED: ErrorCategory.CANCELLED,
    }.get(result.status, ErrorCategory.ENGINE)
    if result.error:
        category = result.error.category
    detail = result.error.message if result.error else f"the run ended as {result.status}"
    return _failed(Gate.PROCESS, category, detail)


def check_format(
    result: ExecutionResult, schema: type[BaseModel] | None
) -> tuple[GateResult, BaseModel | None]:
    """G2. The failure text is sent back to the agent, so it names the fields."""
    if schema is None:
        return _passed(Gate.FORMAT, "free text"), None
    data = result.structured_output
    if data is None:
        from .adapters.base import find_json

        data = find_json(result.assistant_output)
    if data is None:
        detail = "answer: no JSON object found"
        return _failed(Gate.FORMAT, ErrorCategory.INVALID_OUTPUT, detail), None
    try:
        parsed = schema.model_validate(data, extra="forbid")
    except ValidationError as e:
        lines = [f"{'.'.join(map(str, x['loc'])) or 'answer'}: {x['msg']}" for x in e.errors()[:8]]
        return _failed(Gate.FORMAT, ErrorCategory.INVALID_OUTPUT, "; ".join(lines)), None
    return _passed(Gate.FORMAT), parsed


def check_scope(
    changed: list[ChangedFile], writes: str | None, paths: Paths, allow_manifests: bool, write_paths=()
) -> GateResult:
    """G3. A role that may not write must have changed nothing."""
    files = [f.path for f in changed]
    if writes is None:
        bad = [f"{f} (this role may not change files)" for f in files]
    else:
        bad = violations(files, writes, paths, allow_manifests, write_paths)
    if bad:
        return _failed(
            Gate.SCOPE, ErrorCategory.SCOPE, "You changed files outside your role: " + ", ".join(bad)
        )
    return _passed(Gate.SCOPE)


def _problem(root: Path, name: str) -> str | None:
    """Why a file that was added or modified is not evidence of work, or None."""
    path = root / name
    if not path.resolve().is_relative_to(root.resolve()):
        return "points outside the workspace"
    if not path.exists():
        return "is missing"
    if not path.is_file():
        return None  # a submodule or other entry with no content of its own
    data = path.read_bytes()
    if b"\0" in data:
        return None
    text = data.decode("utf-8", errors="replace").lstrip("\ufeff")
    suffix = path.suffix.lower()
    if not text.strip():
        needed = suffix in MUST_HAVE_CONTENT and path.name not in MAY_BE_EMPTY
        return "is empty" if needed else None
    if suffix not in DOCS:
        for m in ELIDED.finditer(text):
            if m["dots"] or m["more"] or m["same"]:
                return f"has a placeholder instead of code: {m[0].strip()[:80]!r}"
    if len(text) <= SMALL and all(FILLER.fullmatch(COMMENT_MARKS.sub("", s)) for s in text.splitlines()):
        return "contains only a placeholder"
    return None


def check_evidence(changed: list[ChangedFile], root: Path, requires_changes: bool) -> GateResult:
    """G4. What was claimed must exist on disk."""
    if requires_changes and not changed:
        detail = "No files were changed. Use your edit tools to make the change in the workspace."
        return _failed(Gate.EVIDENCE, ErrorCategory.EVIDENCE, detail)
    bad = [f"{f.path} {why}" for f in changed if f.change != "deleted" and (why := _problem(root, f.path))]
    if bad:
        return _failed(Gate.EVIDENCE, ErrorCategory.EVIDENCE, "; ".join(bad[:8]))
    return _passed(Gate.EVIDENCE)


def check_tests(checks: list[CheckResult]) -> GateResult:
    """G5. No checks means undecided, not passed."""
    if not checks:
        return GateResult(gate=Gate.TESTS, passed=None, detail="no checks ran")
    if failed := [c.name for c in checks if not c.passed]:
        missing = all(c.missing for c in checks if not c.passed)
        category = ErrorCategory.MISSING_BINARY if missing else ErrorCategory.EVIDENCE
        return _failed(Gate.TESTS, category, "checks failed: " + ", ".join(failed))
    return _passed(Gate.TESTS)


def _plain(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.lower()))


def check_acceptance(criteria: list[str], met: list[str], not_met: list[str]) -> GateResult:
    """G6. Anything listed as not met fails.

    Reviewers reword criteria, so text that does not match is not a failure. Each reworded entry in
    `met` is taken to cover one criterion; criteria left over after that are unresolved (passed=None).
    """
    if not_met:
        return _failed(Gate.ACCEPTANCE, ErrorCategory.EVIDENCE, "not met: " + "; ".join(not_met))
    wanted, claimed = {_plain(c) for c in criteria}, {_plain(c) for c in met}
    unresolved = len(wanted - claimed) - len(claimed - wanted)
    if unresolved > 0:
        missing = [c for c in criteria if _plain(c) not in claimed]
        detail = f"{unresolved} of {len(criteria)} criteria unresolved, among: " + "; ".join(missing)
        return GateResult(gate=Gate.ACCEPTANCE, passed=None, detail=detail)
    return _passed(Gate.ACCEPTANCE)


def changed_files(cwd: Path) -> list[ChangedFile]:
    """The staged diff of a worktree. Call Workspace.changed(cwd) first: it stages and applies deletions."""
    fields = git(cwd, "diff", "--cached", "--name-status", "--no-renames", "-z").split("\0")
    kinds = {"A": "added", "D": "deleted"}
    return [
        ChangedFile(path=path, change=kinds.get(status, "modified"))
        for status, path in zip(fields[::2], fields[1::2], strict=False)
        if path
    ]


def run_gates(
    result: ExecutionResult,
    *,
    schema: type[BaseModel] | None,
    writes: str | None,
    paths: Paths,
    allow_manifests: bool,
    root: Path,
    requires_changes: bool,
    write_paths: list[str] = (),
) -> list[GateResult]:
    """G1 to G4 on `result.changed_files`, stopping at the first failure. G5 and G6 come later."""
    steps: list[Callable[[], GateResult]] = [
        lambda: check_process(result),
        lambda: check_format(result, schema)[0],
        lambda: check_scope(result.changed_files, writes, paths, allow_manifests, write_paths),
        lambda: check_evidence(result.changed_files, root, requires_changes),
    ]
    gates = []
    for step in steps:
        gates.append(step())
        if gates[-1].passed is False:
            break
    return gates


def proven_by_checks(unmet: str, criteria: list[str], passed: list[str]) -> bool:
    """Whether a criterion the reviewer could not confirm only says that a command FORGE ran must pass.

    Reviewers have no shell and may call such a criterion unmet because they could not run it. The planned
    criterion must say nothing beyond "<command> passes", so any wider claim stays with the reviewer.
    """

    def plain(text: str) -> str:
        return " ".join(text.replace("`", "").split()).strip(" .").lower()

    simple = {f"{plain(command)} {verb}" for command in passed for verb in ("passes", "succeeds")}
    return any(
        plain(c) in simple and re.match(re.escape(plain(c)) + r"(?!\w)", plain(unmet)) for c in criteria
    )


BIG_CHANGE = 3000  # added or removed lines, above which the reviewer is told


@dataclass(frozen=True)
class ChangeGate:
    """A verdict on the whole change of a run. None means a person or the reviewer has to judge it."""

    kind: str  # diff or security
    name: str
    passed: bool | None
    detail: str = ""


def check_change(ws: Workspace, base_sha: str, paths: Paths, planned: list[str]) -> list[ChangeGate]:
    """Look at everything the run changed. Each attempt was already held to its role; this is the sum."""
    files = [f for f in git(ws.main, "diff", "--name-only", "-z", base_sha, "HEAD").split("\0") if f]
    bad = [f for f in files if matches(f, PROTECTED + paths.protected)]
    gates = [ChangeGate("diff", "protected files", not bad, ", ".join(bad))]
    counts = [line.split("\t")[:2] for line in ws.diff(base_sha, "--numstat").splitlines()]
    lines = sum(int(n) for pair in counts for n in pair if n.isdigit())
    big = f"{lines} lines in {len(files)} files" if lines > BIG_CHANGE else ""
    gates.append(ChangeGate("diff", "size of the change", None if big else True, big))
    if planned:
        # Planners guess files, so this informs the reviewer instead of failing work that is otherwise right.
        extra = [f for f in files if not overlap([f], planned)]
        gates.append(
            ChangeGate("diff", "files the plan did not name", None if extra else True, ", ".join(extra))
        )
    patch = ws.diff(base_sha, "--unified=0")
    found, name = set(), ""
    for line in patch.splitlines():
        if line.startswith("+++ "):
            name = line[6:]
        elif line.startswith("+") and redact(line) != line:
            found.add(name)
    detail = f"text that looks like a credential was added in {', '.join(sorted(found))}" if found else ""
    gates.append(ChangeGate("security", "credentials in the change", None if found else True, detail))
    return gates
