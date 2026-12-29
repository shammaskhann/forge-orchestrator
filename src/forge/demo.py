"""Made-up data for the Command Center's demo mode. Nothing here describes a real project, service or account.

One request is followed from the first message to the delivery, with a rejected attempt, a failed check, a refused
tool call and one that waits for the user. Times are fixed, so screenshots can be compared.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

from . import api

START = datetime(2026, 12, 29, 9, 0, tzinfo=UTC)
RUN, PROJECT = "261229-demo", "Corner Shop"
END = 1010  # seconds the featured run lasts


def at(seconds: float) -> str:
    return (START + timedelta(seconds=seconds)).isoformat()


TASKS: list[dict[str, Any]] = [
    {"id": 1, "key": "design", "kind": "design", "title": "Design the reset flow", "agent": "architect",
     "capabilities": ["architecture.design"], "after": [], "resource": "standard",
     "acceptance": ["Every interface the builders need is written down"],
     "why": "offers architecture.design; first engine is ready"},
    {"id": 2, "key": "schema", "kind": "build", "title": "Store reset tokens", "agent": "database-engineer",
     "capabilities": ["database.schema"], "after": ["design"], "files": ["migrations/**", "src/shop/db/**"],
     "acceptance": ["Only a hash of the token is stored", "A token expires after 30 minutes"],
     "why": "offers database.schema"},
    {"id": 3, "key": "reset-api", "kind": "build", "title": "Reset request and confirm endpoints", "agent": "backend-dev",
     "capabilities": ["backend.api"], "after": ["design", "schema"], "files": ["src/shop/api/**"],
     "acceptance": ["The answer is the same whether or not the address is known", "A used token is refused"],
     "why": "offers backend.api; python project"},
    {"id": 4, "key": "reset-pages", "kind": "build", "title": "Forgot password pages", "agent": "frontend-dev",
     "capabilities": ["frontend.ui"], "after": ["design"], "files": ["web/src/reset/**"],
     "acceptance": ["Works with the keyboard only", "Shows a clear message for an expired link"],
     "why": "offers frontend.ui"},
    {"id": 5, "key": "tests", "kind": "build", "title": "Tests for the whole flow", "agent": "test-engineer",
     "capabilities": ["qa.test_design"], "after": ["design"], "files": ["tests/**"], "resource": "light",
     "acceptance": ["Covers expiry, reuse and unknown addresses"], "why": "offers qa.test_design"},
    {"id": 6, "key": "check-1", "kind": "check", "title": "Run the project's checks", "agent": "", "resource": "heavy",
     "after": ["reset-api", "reset-pages", "tests"], "why": "FORGE runs these itself"},
    {"id": 7, "key": "triage-1", "kind": "triage", "title": "Find why a check failed", "agent": "cto",
     "capabilities": ["qa.failure_analysis"], "after": ["check-1"], "revision": 2, "why": "offers qa.failure_analysis"},
    {"id": 8, "key": "fix-1", "kind": "fix", "title": "Refuse a token that was already used", "agent": "backend-dev",
     "capabilities": ["backend.api"], "after": ["triage-1"], "revision": 2, "files": ["src/shop/api/**"],
     "why": "the cause is in the code"},
    {"id": 9, "key": "check-2", "kind": "check", "title": "Run the checks again", "agent": "", "resource": "heavy",
     "after": ["fix-1"], "revision": 2, "why": "FORGE runs these itself"},
    {"id": 10, "key": "review", "kind": "review", "title": "Review the change", "agent": "code-reviewer",
     "capabilities": ["review.change", "security.review"], "after": ["check-2"],
     "why": "offers both; uses another engine than the authors"},
    {"id": 11, "key": "report", "kind": "report", "title": "Write the report and docs", "agent": "technical-writer",
     "capabilities": ["docs.authoring"], "after": ["review"], "files": ["docs/**", "README.md"], "resource": "light",
     "why": "offers docs.authoring"},
]  # fmt: skip

# task id (None: planning), agent, engine, start, end, status, tokens in/out/cached, files, what it did
ATTEMPTS: list[dict[str, Any]] = [
    {"task": None, "agent": "cto", "engine": "claude", "span": (4, 62), "tokens": (9100, 1450, 21000),
     "steps": [("read", "README.md"), ("search", "password"), ("read", "src/shop/api/accounts.py"),
               ("say", "Splitting the work so the pages and the API can be built side by side.")]},
    {"task": 1, "agent": "architect", "engine": "claude", "span": (106, 171), "tokens": (12400, 2100, 30500),
     "steps": [("read", "src/shop/api/accounts.py"), ("tool", "github issue_get: corner-shop #18"),
               ("read", "src/shop/db/models.py"), ("say", "One table, two endpoints and two pages.")]},
    {"task": 2, "agent": "database-engineer", "engine": "claude", "span": (178, 246), "tokens": (8300, 1900, 18800),
     "files": ["migrations/0007_reset_tokens.sql", "src/shop/db/reset_tokens.py"],
     "steps": [("read", "migrations/0006_orders.sql"), ("edit", "migrations/0007_reset_tokens.sql"),
               ("edit", "src/shop/db/reset_tokens.py")]},
    {"task": 4, "agent": "frontend-dev", "engine": "opencode", "span": (180, 332), "tokens": (15800, 4300, None),
     "files": ["web/src/reset/RequestPage.jsx", "web/src/reset/ConfirmPage.jsx", "web/src/routes.jsx"],
     "steps": [("read", "web/src/routes.jsx"), ("search", "useForm"), ("edit", "web/src/reset/RequestPage.jsx"),
               ("edit", "web/src/reset/ConfirmPage.jsx"), ("edit", "web/src/routes.jsx")]},
    {"task": 5, "agent": "test-engineer", "engine": "opencode", "span": (250, 368), "tokens": None,
     "files": ["tests/test_password_reset.py"],
     "steps": [("read", "tests/conftest.py"), ("edit", "tests/test_password_reset.py"),
               ("say", "Covered expiry, reuse and unknown addresses.")]},
    {"task": 3, "agent": "backend-dev", "engine": "opencode", "span": (254, 338), "tokens": (9900, 2600, None),
     "status": "failed", "outcome": "changed files outside its task",
     "error": "tests/test_accounts.py (tests belong to the test engineer)",
     "next": "Asking for the work again, with the reason.", "files": ["src/shop/api/reset.py", "tests/test_accounts.py"],
     "steps": [("read", "src/shop/api/accounts.py"), ("edit", "src/shop/api/reset.py"), ("edit", "tests/test_accounts.py")]},
    {"task": 3, "agent": "backend-dev", "engine": "claude", "span": (346, 452), "tokens": (13100, 3700, 26400),
     "files": ["src/shop/api/reset.py", "src/shop/mail.py"],
     "steps": [("read", "src/shop/api/reset.py"), ("tool", "time get_current_time: Etc/UTC"),
               ("edit", "src/shop/api/reset.py"), ("denied", "github issue_close"), ("edit", "src/shop/mail.py")]},
    {"task": 7, "agent": "cto", "engine": "claude", "span": (520, 556), "tokens": (6200, 700, 14100),
     "steps": [("read", "src/shop/api/reset.py"), ("say", "The token is checked before it is marked as used.")]},
    {"task": 8, "agent": "backend-dev", "engine": "claude", "span": (562, 628), "tokens": (7800, 1200, 19900),
     "files": ["src/shop/api/reset.py"],
     "steps": [("read", "src/shop/api/reset.py"), ("edit", "src/shop/api/reset.py")]},
    {"task": 10, "agent": "code-reviewer", "engine": "antigravity", "span": (694, 792), "tokens": (21400, 1800, None),
     "steps": [("read", "src/shop/api/reset.py"), ("search", "compare_digest"), ("read", "tests/test_password_reset.py"),
               ("say", "No serious findings. One small suggestion about the mail text.")]},
    {"task": 11, "agent": "technical-writer", "engine": "opencode", "span": (800, 868), "tokens": (7300, 1500, None),
     "files": ["docs/accounts.md"], "steps": [("read", "docs/accounts.md"), ("edit", "docs/accounts.md")]},
]  # fmt: skip
CHECKS = {6: (456, 514, False), 9: (632, 688, True)}

CALLS: list[dict[str, Any]] = [
    {"t": 18, "agent": "cto", "task": None, "to": ("forge", "search"), "risk": "read_only", "target": "password", "ms": 140},
    {"t": 30, "agent": "cto", "task": None, "to": ("github", "issue_get"), "risk": "read_only", "target": "corner-shop #18", "ms": 412},
    {"t": 122, "agent": "architect", "task": 1, "to": ("github", "issue_get"), "risk": "read_only", "target": "corner-shop #18", "ms": 388},
    {"t": 200, "agent": "database-engineer", "task": 2, "to": ("forge", "read_file"), "risk": "read_only", "target": "migrations/0006_orders.sql", "ms": 12},
    {"t": 214, "agent": "frontend-dev", "task": 4, "to": ("forge", "search"), "risk": "read_only", "target": "useForm", "ms": 96},
    {"t": 296, "agent": "test-engineer", "task": 5, "to": ("forge", "git_diff"), "risk": "read_only", "target": "reset-pages", "ms": 58},
    {"t": 372, "agent": "backend-dev", "task": 3, "to": ("time", "get_current_time"), "risk": "read_only", "target": "Etc/UTC", "ms": 31},
    {"t": 408, "agent": "backend-dev", "task": 3, "to": ("github", "issue_close"), "risk": None, "target": "corner-shop #18", "ms": None,
     "decision": "denied", "reason": "issue_close is not on the list of tools this integration may use."},
    {"t": 456, "agent": "", "task": 6, "to": ("forge", "run_check"), "risk": "write_local", "target": "tests", "ms": 58000, "status": "failed",
     "error": "1 of 48 tests failed"},
    {"t": 532, "agent": "cto", "task": 7, "to": ("forge", "read_file"), "risk": "read_only", "target": "src/shop/api/reset.py", "ms": 9},
    {"t": 632, "agent": "", "task": 9, "to": ("forge", "run_check"), "risk": "write_local", "target": "tests", "ms": 56000},
    {"t": 730, "agent": "code-reviewer", "task": 10, "to": ("forge", "search"), "risk": "read_only", "target": "compare_digest", "ms": 74},
    {"t": 852, "agent": "technical-writer", "task": 11, "to": ("github", "comment_create"), "risk": "external_write",
     "target": "corner-shop #18", "ms": None, "decision": "approval_required", "approval": 2,
     "reason": "Others can see it, so you decide."},
]  # fmt: skip

DIFF = """diff --git a/src/shop/api/reset.py b/src/shop/api/reset.py
new file mode 100644
--- /dev/null
+++ b/src/shop/api/reset.py
@@ -0,0 +1,14 @@
+from hmac import compare_digest
+
+
+def confirm(token: str, password: str, store, now) -> bool:
+    row = store.find(hash_token(token))
+    if row is None or row.used or row.expires_at <= now:
+        return False
+    if not store.mark_used(row.id):  # someone else was faster
+        return False
+    store.set_password(row.account_id, password)
+    return True
diff --git a/docs/accounts.md b/docs/accounts.md
--- a/docs/accounts.md
+++ b/docs/accounts.md
@@ -12,3 +12,7 @@
 Customers sign in with their email address and password.
+
+## Forgotten passwords
+
+A reset link works once, for 30 minutes.
"""


def _tokens(counts) -> api.Tokens:
    if counts is None:
        return api.Tokens()
    return api.Tokens(input=counts[0], output=counts[1], cached=counts[2], source="cli_report")


def _attempts() -> list[api.AttemptView]:
    made, seen = [], {}
    for n, a in enumerate(ATTEMPTS, 1):
        begin, end = a["span"]
        number = seen[a["task"]] = seen.get(a["task"], 0) + 1
        failed = a.get("status") == "failed"
        gates = [api.GateView(gate=g, name=name, passed=not (failed and g == "G3"), at=at(end),
                              detail=a.get("error", "") if failed and g == "G3" else "", task_id=a["task"])
                 for g, name in (("G1", "Process ended well"), ("G2", "Answer in the right form"),
                                 ("G3", "Only allowed files changed"), ("G4", "Work is there to see"))]  # fmt: skip
        skills = [api.SkillChoice(id="global.secure-coding", version="1.1.0", why="required for everyone who writes code", tokens=310),
                  api.SkillChoice(id="engineering.api-design", version="1.0.0", why="covers backend.api", tokens=280)]  # fmt: skip
        made.append(api.AttemptView(
            id=n, uuid=f"demo-{n:02}", run_id=RUN, task_id=a["task"], stage=TASKS[a["task"] - 1]["kind"] if a["task"] else "plan",
            agent=a["agent"], engine=a["engine"], model={"claude": "default", "opencode": "free model", "antigravity": "default"}[a["engine"]],
            status=a.get("status", "succeeded"), outcome=a.get("outcome", "succeeded"), error=a.get("error", ""), next=a.get("next", ""),
            attempt=number, previous=f"demo-{n - 1:02}" if number > 1 else None, started_at=at(begin), ended_at=at(end), exit_code=0,
            timeout_minutes=30, tokens=_tokens(a["tokens"]), usd=None, peak_mb={"claude": 214, "opencode": 452, "antigravity": 405}[a["engine"]],
            files=a.get("files", []), gates=gates,
            context=api.ContextView(
                skills=skills[:1] if a["agent"] in ("cto", "architect", "code-reviewer") else skills,
                left_out=[api.SkillChoice(id="engineering.database-design", version="1.0.0", why="this task needs no database work")],
                files=[api.SkillChoice(id="src/shop/api/accounts.py", why="named in the task", tokens=640)], tokens=2900, hash="demo"),
            steps=[api.Step(kind=k, text=t, at=at(begin + (end - begin) * (i + 0.4) / (len(a["steps"]) + 0.6)))
                   for i, (k, t) in enumerate(a["steps"])],
        ))  # fmt: skip
    return made


def _events(attempts: list[api.AttemptView]) -> list[api.EventView]:
    """The audit trail, in the words state.py uses."""
    rows: list[tuple] = [
        (0, "workflow_started", "", None, None, {"after": "running"}),
        (62, "approval_requested", "The plan is ready", None, None, {"kind": "plan"}),
        (100, "approval_decided", "Plan approved", None, None, {"kind": "plan", "decision": "approved"}),
        (518, "graph_revised", "Added triage, a fix and new checks", None, None, {"revision": 2}),
        (872, "approval_requested", "Ready for you", None, None, {"kind": "delivery"}),
    ]
    for t in TASKS:
        tries = [a for a in attempts if a.task_id == t["id"]]
        begin = 104 if t["id"] == 1 else 518 if t.get("revision") == 2 else 101
        rows.append((begin, "task_created", t["title"], t["id"], None, {"after": "pending"}))
        spans = [(_s(a.started_at), _s(a.ended_at), a.status == "succeeded", a.uuid) for a in tries]
        if t["id"] in CHECKS:
            spans = [(*CHECKS[t["id"]], None)]
        for n, (begin, end, ok, uuid) in enumerate(spans):
            rows.append((begin - 2, "task_dispatched", t["title"], t["id"], uuid, {"after": "queued"}))
            rows.append((begin, "run_started", t["title"], t["id"], uuid, {"after": "running"}))
            rows.append((end, "run_finished", t["title"], t["id"], uuid, {"after": "validating"}))
            after = "succeeded" if ok or n == len(spans) - 1 and t["kind"] == "check" else "retry_wait"
            name = "task_succeeded" if after == "succeeded" else "retry_scheduled"
            rows.append((end + 2, name, t["title"], t["id"], uuid, {"after": after}))
            if t["kind"] == "check":
                rows.append(
                    (
                        end + 1,
                        "gate_passed" if ok else "gate_failed",
                        "tests",
                        t["id"],
                        None,
                        {"name": "tests"},
                    )
                )
    rows.sort(key=lambda r: r[0])
    return [
        api.EventView(id=n, at=at(when), run_id=RUN, type=kind, message=text, task_id=task, run_uuid=uuid, data=data,
                      actor="user" if kind == "approval_decided" else "forge")
        for n, (when, kind, text, task, uuid, data) in enumerate(rows, 1)
    ]  # fmt: skip


def _s(stamp: str | None) -> float:
    return (datetime.fromisoformat(stamp) - START).total_seconds() if stamp else 0


def _calls() -> list[api.CallView]:
    rows = []
    for n, c in enumerate(CALLS, 1):
        decision = c.get("decision", "allowed")
        status = c.get("status") or {"allowed": "succeeded"}.get(decision, decision)
        rows.append(api.CallView(
            id=n, at=at(c["t"]), finished_at=at(c["t"] + (c["ms"] or 0) / 1000), integration_id=c["to"][0], operation=c["to"][1],
            risk=c["risk"], decision=decision, reason=c.get("reason", "Allowed within its scope."), status=status, error=c.get("error"),
            error_code="denied" if decision == "denied" else None, actor="agent" if c["agent"] else "forge", agent_id=c["agent"],
            project_id=1, run_id=RUN, task_id=c["task"], target=c["target"], arguments={"target": c["target"]},
            attempts=1 if decision == "allowed" else 0, latency_ms=c["ms"], correlation_id=f"demo{n:04}", approval_id=c.get("approval"),
        ))  # fmt: skip
    return rows


def _approvals() -> list[api.ApprovalView]:
    return [
        api.ApprovalView(id="workflow:1", kind="plan", status="approved", title="Start building this plan", target=PROJECT, risk="write_local",
                         run_id=RUN, project=PROJECT, agent="cto", reason="Five tasks. No new packages.", created_at=at(62), decided_at=at(100)),
        api.ApprovalView(id="tool:2", kind="tool", status="pending", title="Comment on an issue", target="corner-shop #18", risk="external_write",
                         run_id=RUN, task_id=11, project=PROJECT, agent="technical-writer", reason="Others can see it, so you decide.",
                         preview={"body": "Password reset is ready for review. Links work once, for 30 minutes."},
                         created_at=at(852), expires_at=at(852 + 86400)),
        api.ApprovalView(id="workflow:3", kind="delivery", status="pending", title="Accept the finished work", target=f"forge/{RUN}",
                         risk="write_local", run_id=RUN, project=PROJECT, agent="technical-writer",
                         reason="All checks passed and the review found nothing serious.", created_at=at(872)),
    ]  # fmt: skip


REQUEST = "Let customers reset a forgotten password by email. A link must work only once and stop working after 30 minutes."


def _card() -> api.WorkflowCard:
    return api.WorkflowCard(
        id=RUN, title="Let customers reset a forgotten password by email", request=REQUEST, project_id=1, project=PROJECT, status="waiting",
        stage="delivery", template="feature", done=11, total=11, current="Ready for you", agents=sorted({a["agent"] for a in ATTEMPTS}),
        needs_you=True, reason="Ready for you", revision=2, attempts=len(ATTEMPTS), retries=1, created_at=at(0), updated_at=at(872),
    )  # fmt: skip


def _workflow() -> api.WorkflowDetail:
    attempts, approvals = _attempts(), _approvals()
    tasks = [api.TaskView(
        id=t["id"], run_id=RUN, key=t["key"], kind=t["kind"], title=t["title"], agent=t["agent"], agent_reason=t["why"],
        capabilities=t.get("capabilities", []), status="succeeded",
        depends_on=[api.DependsOn(task=k, condition="finished" if t["kind"] == "triage" else "succeeded") for k in t["after"]],
        acceptance=t.get("acceptance", []), files=t.get("files", []), resource=t.get("resource", "standard"), revision=t.get("revision", 1),
        attempts=sum(a.task_id == t["id"] for a in attempts), max_attempts=2, timeout_minutes=30,
        risk="medium" if t["key"] == "schema" else "low",
    ) for t in TASKS]  # fmt: skip
    planned = [
        {"key": t.key, "title": t.title, "agent": t.agent, "depends_on": [d.task for d in t.depends_on]}
        for t in tasks
    ]
    plan_tasks = [{"key": t.key, "title": t.title, "agent": t.agent, "description": "", "depends_on": [d.task for d in t.depends_on],
                   "acceptance": t.acceptance} for t in tasks if t.kind == "build"]  # fmt: skip
    return api.WorkflowDetail(
        card=_card(), waiting_for="delivery", fix_round=1, checks=[api.CheckView(name="tests", passed=True, detail="48 passed"),
                                                                    api.CheckView(name="lint", passed=True)],
        plan={"summary": "Add a reset link that works once, two pages and tests.",
              "requirements": ["A customer can ask for a reset link by email", "A link works once and for 30 minutes",
                               "The answer never tells whether an address is known"],
              "acceptance_criteria": ["A used link is refused", "An expired link is refused", "All checks pass"],
              "open_questions": [], "new_dependencies": [], "tasks": plan_tasks},
        design={"overview": "One table holds hashed tokens. Two endpoints and two pages use it.",
                "files": ["src/shop/api/reset.py", "src/shop/db/reset_tokens.py", "web/src/reset/"],
                "interfaces": "POST /api/reset {email} -> 202\nPOST /api/reset/confirm {token, password} -> 204 or 400",
                "decisions": ["Store a hash, never the token", "Mark the token as used and change the password in one step"]},
        review={"summary": "The change does what was asked. Tokens are hashed, used once and expire.", "independent": True,
                "criteria_met": ["A used link is refused", "An expired link is refused"], "criteria_not_met": [],
                "findings": [{"severity": "minor", "area": "code", "file": "src/shop/mail.py", "issue": "The mail does not say how long the link works.",
                              "suggestion": "Add the 30 minutes to the text."}]},
        tasks=tasks, attempts=attempts, events=_events(attempts), approvals=approvals, calls=_calls(),
        gates=[api.GateView(gate="checks", name="tests", passed=False, detail="1 of 48 failed: a used token was accepted", evidence="check-tests.out", task_id=6, at=at(515)),
               api.GateView(gate="checks", name="tests", passed=True, detail="48 passed", evidence="check-tests.out", task_id=9, at=at(689)),
               api.GateView(gate="checks", name="lint", passed=True, evidence="check-lint.out", task_id=9, at=at(689)),
               api.GateView(gate="review", name="No serious finding is open", passed=True, evidence="review.json", task_id=10, at=at(794))],
        artifacts=[api.ArtifactView(id=1, kind="plan", name="plan.json", created_at=at(62)), api.ArtifactView(id=2, kind="design", name="design.md", task_id=1, created_at=at(171)),
                   api.ArtifactView(id=3, kind="partial-diff", name="reset-api-rejected.patch", task_id=3, created_at=at(339)),
                   api.ArtifactView(id=4, kind="review", name="review.json", task_id=10, created_at=at(792)), api.ArtifactView(id=5, kind="report", name="report.md", task_id=11, created_at=at(870))],
        revisions=[api.RevisionView(revision=1, reason="First plan", author="cto", plan_hash="demo-plan-1", created_at=at(62), approved_at=at(100), tasks=[t for t in planned if t["key"] not in ("triage-1", "fix-1", "check-2")]),
                   api.RevisionView(revision=2, reason="A check failed, so triage, a fix and new checks were added", author="forge", plan_hash="demo-plan-2", created_at=at(518), approved_at=at(518), tasks=planned)],
        conversation=[api.Message(id=1, at=at(62), kind="approval", message="The plan is ready", ask="plan", decision="approved"),
                      api.Message(id=2, at=at(338), kind="retry", message="Backend Developer changed a test file. Trying again, with the reason."),
                      api.Message(id=3, at=at(515), kind="check", message="tests FAILED: a used link was accepted"),
                      api.Message(id=4, at=at(689), kind="check", message="tests passed, lint passed"),
                      api.Message(id=5, at=at(792), kind="review", message="no serious findings, 1 minor"),
                      api.Message(id=6, at=at(872), kind="approval", message="Ready for you", ask="delivery", decision="pending")],
        report="# Password reset\n\nCustomers can ask for a link that works **once**, for 30 minutes.\n\n## Checks\n\n- tests: 48 passed\n- lint: passed\n",
        can=["accept", "merge", "reject", "cancel"], server_time=at(END),
    )  # fmt: skip


AGENTS = [
    ("cto", "Lead", "leadership", "Turns a request into a plan and decides what happens after a failure.", "planning", ["requirements.analysis", "planning.delivery", "qa.failure_analysis"], None, ["claude", "antigravity"]),
    ("architect", "Architect", "engineering", "Designs a change and its exact interfaces.", "planning", ["architecture.design"], None, ["claude", "antigravity"]),
    ("backend-dev", "Backend Developer", "engineering", "Server-side code, command-line tools and libraries.", "code_implementation", ["backend.api", "backend.integration"], "code", ["claude", "opencode"]),
    ("frontend-dev", "Frontend Developer", "engineering", "Screens, components and styling.", "code_implementation", ["frontend.ui", "frontend.integration"], "code", ["claude", "opencode"]),
    ("database-engineer", "Database Engineer", "engineering", "Tables, migrations and queries.", "code_implementation", ["database.schema", "database.query"], "code", ["claude", "opencode"]),
    ("test-engineer", "Test Engineer", "quality", "Writes tests from the requirements.", "test_writing", ["qa.test_design"], "tests", ["opencode", "claude"]),
    ("code-reviewer", "Code Reviewer", "quality", "Judges a finished change against its requirements.", "review", ["review.change", "security.review"], None, ["antigravity", "claude"]),
    ("technical-writer", "Technical Writer", "documentation", "Guides, references and the report.", "documentation", ["docs.authoring"], "docs", ["opencode", "claude"]),
]  # fmt: skip
SKILLS = [
    ("global.secure-coding", "Input checks, secrets and safe defaults", True, []),
    ("global.debugging", "Find the cause before changing code", False, ["qa.failure_analysis"]),
    ("engineering.api-design", "Clear, stable HTTP interfaces", False, ["backend.api"]),
    ("engineering.python-backend", "Python services and libraries", False, ["backend.api"]),
    ("engineering.database-design", "Tables, keys and migrations", False, ["database.schema"]),
    ("quality.test-design", "Tests that prove the requirements", False, ["qa.test_design"]),
    ("quality.code-review", "What to look for in a change", False, ["review.change"]),
    ("documentation.technical-docs", "Short, exact documentation", False, ["docs.authoring"]),
]


def _agents(attempts) -> list[api.AgentView]:
    return [api.AgentView(
        id=i, name=name, version="1.1.0", department=dept, purpose=purpose, engines=engines, profile=profile, capabilities=caps, writes=writes,
        required_skills=["global.secure-coding"] if writes == "code" else [], skills=[s[0] for s in SKILLS if set(s[3]) & set(caps)],
        timeout_minutes=30, max_attempts=2, hash=f"demo-{i}", yaml=f"id: {i}\nname: {name}\nprofile: {profile}\ncapabilities: [{', '.join(caps)}]\n",
        tools=["forge/read_file", "forge/search", "github/issue_get", "time/get_current_time"], attempts=sum(a.agent == i for a in attempts),
        accepted=sum(a.agent == i and a.status == "succeeded" for a in attempts),
    ) for i, name, dept, purpose, profile, caps, writes, engines in AGENTS]  # fmt: skip


def _schema(**props: str) -> dict[str, Any]:
    return {
        "type": "object",
        "required": [k for k in props],
        "properties": {k: {"type": v} for k, v in props.items()},
        "additionalProperties": False,
    }


def _integrations() -> list[api.IntegrationView]:
    everyone = [a[0] for a in AGENTS]
    op = api.OperationView
    return [
        api.IntegrationView(id="forge", kind="native", name="Repository tools", description="FORGE's own tools for one task's copy of the project", version="1.0.0", enabled=True,
            trust="official", source="builtin", state="healthy", projects=["*"], agents=everyone, receives_code=True, calls=7, failures=1, checked_at=at(1000),
            operations=[op(name="read_file", description="Read part of a file", input_schema=_schema(path="string"), risk="read_only", idempotent=True, access="allowed", why="Allowed within its scope.", reviewed=True),
                        op(name="search", description="Find text in the project", input_schema=_schema(text="string"), risk="read_only", idempotent=True, access="allowed", why="Allowed within its scope.", reviewed=True),
                        op(name="apply_patch", description="Change files in the task's own copy", input_schema=_schema(patch="string"), risk="write_local", access="allowed", why="Allowed within its scope.", reviewed=True),
                        op(name="run_check", description="Run one of the project's registered checks", input_schema=_schema(name="string"), risk="write_local", access="allowed", why="Allowed within its scope.", reviewed=True)]),
        api.IntegrationView(id="time", kind="mcp_server", name="Time", description="Reference MCP server for dates and time zones", version="2026.12.18", enabled=True, trust="official", source="global",
            state="healthy", transport="stdio", target="uvx mcp-server-time", protocol_version="2026-07-28", server_version="2026.12.18", latency_ms=31, projects=["*"], agents=everyone, calls=1, checked_at=at(1000),
            operations=[op(name="get_current_time", description="The time in a time zone", input_schema=_schema(timezone="string"), risk="read_only", access="allowed", why="Allowed within its scope.", reviewed=True),
                        op(name="convert_time", description="Convert a time between zones", input_schema=_schema(source_timezone="string", time="string", target_timezone="string"), access="denied", why="Nobody has reviewed this tool yet.")]),
        api.IntegrationView(id="github", kind="connector", name="GitHub", description="Issues, pull requests and check results", adapter="github", version="1.0.0", enabled=True, trust="official", source="global",
            state="degraded", detail="12 requests left this hour", target="https://api.github.com", auth_ref="secretref://github/token", auth_status="missing", latency_ms=402, projects=["Corner Shop"], agents=everyone, calls=4, failures=1,
            checked_at=at(1000), limits={"limit": 60, "remaining": 12},
            operations=[op(name="issue_get", description="Read one issue", input_schema=_schema(owner="string", repo="string", number="integer"), risk="read_only", idempotent=True, access="allowed", why="Allowed within its scope.", reviewed=True),
                        op(name="comment_create", description="Comment on an issue", input_schema=_schema(owner="string", repo="string", number="integer", body="string"), risk="external_write", access="approval_required", why="Others can see it, so you decide.", reviewed=True),
                        op(name="pr_merge", description="Merge a pull request", input_schema=_schema(owner="string", repo="string", number="integer"), risk="destructive", access="denied", why="Not on the list of allowed tools.", reviewed=True)]),
        api.IntegrationView(id="demo-models", kind="model_provider", name="Example model API", description="A direct model API", adapter="openai_compatible", version="1.0.0", enabled=False, trust="reviewed", source="global",
            state="auth_required", detail="No key is stored yet", target="https://models.example.com/v1", auth_ref="secretref://demo-models/key", auth_status="missing",
            models=[{"id": "example-small", "context_limit": 128000, "tool_calling": "supported", "structured_output": "supported", "streaming": "supported"}, {"id": "example-large", "context_limit": None, "tool_calling": "unknown", "structured_output": "unknown", "streaming": "supported"}]),
        *[api.IntegrationView(id=i, kind="agent_runtime", name=n, description=d, adapter="cli", version=v, enabled=True, trust="reviewed", source="builtin", state=s, detail=det, receives_code=True, projects=["*"], agents=everyone, checked_at=at(990), calls=c,
            capabilities={"Edits files": w, "Runs commands": "unsupported", "Uses FORGE's tools": "supported", "Structured answers": st, "Continues a session": "unsupported"})
          for i, n, d, v, s, det, c, w, st in [
              ("claude", "Claude Code", "Coding agent on your own sign-in", "2.1.358", "healthy", "", 6, "supported", "supported"),
              ("antigravity", "Antigravity", "Read-only work and reviews", "1.6.4", "healthy", "", 1, "unsupported", "supported"),
              ("opencode", "OpenCode", "Coding agent with a free model", "1.19.6", "degraded", "Went silent once in the last hour", 4, "supported", "unsupported")]],
    ]  # fmt: skip


def _pulse() -> api.SystemPulse:
    return api.SystemPulse(memory_free_mb=2260, memory_total_mb=8050, memory_needed_mb=1000, cpu_percent=38, disk_free_mb=61200, database="ok",
                           plan_usage={"five_hour": 0.31, "seven_day": 0.12})  # fmt: skip


def _cards() -> list[api.WorkflowCard]:
    def card(i, title, status, stage, done, total, day, project="Corner Shop", **more):
        return api.WorkflowCard(id=i, title=title, request=title, project_id=1 if project == PROJECT else 2, project=project, status=status, stage=stage, done=done, total=total,
                                created_at=at(-86400 * day), updated_at=at(-86400 * day + 1500), attempts=total + more.pop("retries", 0), **more)  # fmt: skip

    return [
        _card(),
        card("261228-a1c4", "Add pages to the order list", "delivered", "delivery", 9, 9, 1, current="Delivered", agents=["backend-dev", "frontend-dev"]),
        card("261228-77e0", "Speed up the product search", "blocked", "check", 6, 9, 1, current="A check failed twice", reason="tests failed after 2 fix rounds", agents=["backend-dev"], retries=3),
        card("261227-09bd", "Send a mail when an order ships", "delivered", "delivery", 8, 8, 2, current="Delivered", agents=["backend-dev", "test-engineer"], retries=1),
        card("261226-e2f8", "Show opening hours per branch", "cancelled", "build", 3, 8, 3, project="Branch Finder", current="Cancelled", agents=["frontend-dev"]),
    ]  # fmt: skip


def responses() -> dict[str, Any]:
    """Every answer the page can ask for in demo mode, by route."""
    flow = _workflow()
    attempts, everything = flow.attempts, _integrations()
    counted = [a for a in attempts if a.tokens.input is not None]
    tokens = api.Tokens(
        input=sum(a.tokens.input for a in counted),
        output=sum(a.tokens.output for a in counted),
        cached=sum(a.tokens.cached or 0 for a in counted),
        source="cli_report",
    )
    blocked = [c for c in flow.calls if c.decision == "denied"]
    shop = api.ProjectView(id=1, name=PROJECT, path="C:\\demo\\corner-shop", exists=True, stack=["python", "react"], branch="main", head="4be19d2", changed=0,
                           remotes=["https://github.com/example/corner-shop"], worktrees=1, workflows=4, health="ok")  # fmt: skip
    finder = api.ProjectView(id=2, name="Branch Finder", path="C:\\demo\\branch-finder", exists=True, stack=["flutter"], branch="main", head="91c07aa", changed=2, worktrees=0, workflows=1,
                             health="warn", problem="2 files are not committed")  # fmt: skip
    data = {
        "overview": api.Overview(
            server_time=at(END), active=RUN, featured=RUN, workflows=_cards(), counts={"active": 1, "waiting": 1, "failed": 1, "delivered": 2}, agents_working=[], approvals_pending=2,
            attention=[api.Attention(severity="ask", title="Accept the finished work", detail="Let customers reset a forgotten password by email", link="/approvals"),
                       api.Attention(severity="ask", title="Comment on an issue", detail="corner-shop #18", link="/approvals"),
                       api.Attention(severity="bad", title="Speed up the product search stopped", detail="tests failed after 2 fix rounds", link="/workflows/261228-77e0"),
                       api.Attention(severity="warn", title="GitHub is slow to answer", detail="12 requests left this hour", link="/integrations/github")],
            tokens=tokens, tokens_unreported=1, pulse=_pulse()),
        "workflows": _cards(), "workflow": flow, "tasks": flow.tasks, "approvals": flow.approvals, "activity": flow.events, "agents": _agents(attempts), "runs": attempts,
        "skills": [api.SkillView(id=i, version="1.0.0", scope=i.split(".")[0], description=d, capabilities=c, policy=p, hash=f"demo-{i}", used=3, used_by=[a[0] for a in AGENTS if set(c) & set(a[5])],
                                 text=f"# {d}\n\nExample text of the skill.\n") for i, d, p, c in SKILLS],
        "capabilities": [api.CapabilityView(id=c, description=f"Example: {c.replace('.', ' ')}", agents=[{"id": a[0], "why": "offers it directly"} for a in AGENTS if c in a[5]], skills=[s[0] for s in SKILLS if c in s[3]])
                         for c in sorted({c for a in AGENTS for c in a[5]})],
        "projects": [shop, finder],
        "repository": api.RepositoryView(project=shop, commits=[{"sha": "4be19d2", "subject": "Merge order pages", "at": at(-80000)}, {"sha": "b81d3f0", "subject": "Add order pages", "at": at(-84000)}],
            protected=[".env", ".github/*", "forge.yaml"], checks=[{"name": "tests", "command": ["pytest", "-q"]}, {"name": "lint", "command": ["ruff", "check"]}], architecture="A small web shop: Python API and React pages.",
            conventions=["Dates are stored in UTC"], worktrees=[api.WorktreeView(task="main", run_id=RUN, branch=f"forge/{RUN}", path="wt\\261229-demo\\main", state="waiting for you", changed=0, why="This delivery is not decided yet.")]),
        "quality": api.Quality(passed=1, failed=1, undecided=0, runs=[
            api.QualityRun(run_id=RUN, title=_card().title, project=PROJECT, checks=flow.checks, gates=flow.gates, findings=flow.review["findings"], coverage=0.82, tests={"passed": 48, "failed": 0, "skipped": 0}, at=at(689)),
            api.QualityRun(run_id="261228-77e0", title="Speed up the product search", project=PROJECT, checks=[api.CheckView(name="tests", passed=False, detail="3 of 51 failed")], tests={"passed": 48, "failed": 3, "skipped": 0}, at=at(-84900))]),
        "integrations": everything, "calls": flow.calls[::-1],
        "routing": [api.RouteView(work=w, agents=ag, needs=needs, chosen=ch, candidates=[
                        api.Candidate(id="claude", kind="agent_runtime", eligible=True, reason="ready"),
                        api.Candidate(id="opencode", kind="agent_runtime", eligible=True, reason="ready; second choice"),
                        api.Candidate(id="antigravity", kind="agent_runtime", eligible=not write, reason="ready" if not write else "cannot edit files"),
                        api.Candidate(id="demo-models", kind="model_provider", model="example-small", eligible=False, reason="switched off")])
                    for w, ag, needs, ch, write in [("Planning and design", ["cto", "architect"], ["read the project"], "claude", False), ("Writing code", ["backend-dev", "frontend-dev", "database-engineer"], ["edit files"], "claude", True),
                                                    ("Review", ["code-reviewer"], ["read the project"], "antigravity", False)]],
        "analytics": api.Analytics(since=at(-86400 * 6), tokens=tokens, unreported=1, attempts=34, usd=None, first_pass=0.78, accepted=0.91, retry_rate=0.12, delivered=2, finished=4, tokens_per_delivery=None,
            by_day=[api.SeriesPoint(label=(START - timedelta(days=6 - d)).date().isoformat(), values={"claude": c, "opencode": o, "antigravity": g}) for d, (c, o, g) in enumerate([(41000, 12000, 9000), (0, 0, 0), (62000, 21000, 18000), (30500, 9400, 0), (55000, 31000, 20100), (71000, 26000, 22000), (69000, 39700, 23200)])],
            by_engine=[{"id": "claude", "attempts": 6, "accepted": 6, "input": 56900, "output": 11050, "unreported": 0, "seconds": 399}, {"id": "opencode", "attempts": 4, "accepted": 3, "input": 33000, "output": 8400, "unreported": 1, "seconds": 422}, {"id": "antigravity", "attempts": 1, "accepted": 1, "input": 21400, "output": 1800, "unreported": 0, "seconds": 98}],
            by_agent=[{"id": a.id, "attempts": a.attempts, "accepted": a.accepted} for a in _agents(attempts)], by_integration=[{"id": i.id, "calls": i.calls, "failures": i.failures, "denied": 1 if i.id == "github" else 0, "latency_ms": i.latency_ms} for i in everything if i.kind in ("native", "connector", "mcp_server")],
            lost_seconds={"changed files outside its task": 84}),
        "security": api.Security(agents=[a[0] for a in AGENTS], rows=[{"integration": i.id, "operation": o.name, "risk": o.risk, "access": {a[0]: o.access if o.risk != "write_local" or a[6] else "denied" for a in AGENTS}} for i in everything for o in i.operations],
            secrets=[api.SecretView(ref="secretref://github/token", status="missing", used_by=["github"], command="forge secret set github/token"), api.SecretView(ref="secretref://demo-models/key", status="missing", used_by=["demo-models"], command="forge secret set demo-models/key")],
            endpoints=[{"integration": "github", "address": "https://api.github.com"}, {"integration": "demo-models", "address": "https://models.example.com/v1"}], blocked=blocked,
            policies=[{"rule": "Unknown tools", "effect": "denied"}, {"rule": "Read", "effect": "allowed within scope"}, {"rule": "Change files", "effect": "only in the task's own copy"}, {"rule": "Change something others see", "effect": "asks you"}, {"rule": "Delete or overwrite", "effect": "always asks you"}, {"rule": "Production", "effect": "off"}]),
        "system": api.System(pulse=_pulse(), config_path="C:\\demo\\.forge\\config.yaml",
            diagnostics=[api.Diagnostic(name="Git", state="ok", detail="2.53"), api.Diagnostic(name="Claude Code", state="ok", detail="2.1.358, signed in"), api.Diagnostic(name="OpenCode", state="warn", detail="Went silent once in the last hour", fix="Nothing to do. FORGE stops it and tries again."), api.Diagnostic(name="Database", state="ok", detail="version 6, no problems found")],
            processes=[api.ProcessView(pid=4120, name="claude", role="Backend Developer", memory_mb=214, cpu_percent=11, seconds=62, children=1)],
            storage=[api.Meter(label="Database", value=3.2, unit="MB"), api.Meter(label="Run records", value=148, unit="MB")], slots=[api.Meter(label="Coding agents", value=0, limit=1), api.Meter(label="Light workers", value=0, limit=1), api.Meter(label="Builds and tests", value=0, limit=1)],
            settings=[api.Setting(group="Execution", key="max_coding_agents", value=1, default=1, help="Agents that write code at the same time"), api.Setting(group="Execution", key="max_fix_rounds", value=2, default=2, help="How often FORGE repairs failed checks by itself"), api.Setting(group="Resources", key="min_free_mb", value=1000, default=1000, help="Memory that must be free before an agent starts")]),
    }  # fmt: skip
    plain = {
        k: [x.model_dump(mode="json") for x in v] if isinstance(v, list) else v.model_dump(mode="json")
        for k, v in data.items()
    }
    return plain | {"diff": {"diff": DIFF}, "start": at(0), "end": at(END)}
