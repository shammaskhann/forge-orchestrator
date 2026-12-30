"""The only place that changes the state of a workflow or a task.

Each change is one transaction: check that the move is legal, write it, move the lease and record the event.
"""

import json
import os
import time
from collections.abc import Callable

import psutil

from .context import redact
from .db import DB, now
from .models import (
    APPROVAL_MOVES,
    TASK_LEASED,
    TASK_MOVES,
    TASK_RECOVERY,
    WORKFLOW_MOVES,
    WORKFLOW_RECOVERY,
    ApprovalStatus,
    Status,
    TaskStatus,
)
from .process import is_alive

WORKFLOW_EVENTS = {
    Status.RUNNING: "workflow_resumed",
    Status.DELIVERED: "workflow_completed",
}  # the others are workflow_<status>
TASK_EVENTS = {
    TaskStatus.QUEUED: "task_dispatched",
    TaskStatus.RUNNING: "run_started",
    TaskStatus.VALIDATING: "run_finished",
    TaskStatus.RETRY_WAIT: "retry_scheduled",
}  # the others are task_<status>
REASON_CHARS = 4000
EVENT_CHARS = 300  # of any text in the audit trail


class IllegalTransition(RuntimeError):
    """A change of state that is not allowed, or that was based on a state that has passed."""


class LeaseLost(IllegalTransition):
    """Another attempt has the task, or none does."""


def process_owner() -> str:
    """This process, told apart from a later one with the same number."""
    me = psutil.Process(os.getpid())
    return f"{me.pid}:{me.create_time()}"


def owner_alive(owner: str) -> bool:
    pid, _, started = owner.partition(":")
    try:
        return is_alive(int(pid), float(started))
    except ValueError:
        return False


def _clean(value, limit: int):
    """Text with secrets masked and cut to size, also inside lists and dicts."""
    if isinstance(value, str):
        return redact(value)[:limit]
    if isinstance(value, dict):
        return {k: _clean(v, limit) for k, v in value.items()}
    return [_clean(v, limit) for v in value] if isinstance(value, list | tuple) else value


class StateService:
    def __init__(
        self,
        db: DB,
        lease_seconds: float = 60,
        owner: str | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.db, self.lease_seconds, self.clock = db, lease_seconds, clock
        self.owner = owner or process_owner()

    # ---- events

    def event(
        self, run_id: str, type: str, *, task_id: int | None = None, run_uuid: str | None = None,
        actor: str = "forge", **payload,
    ) -> None:  # fmt: skip
        """Add to the audit trail: facts only, never prompts, and with secrets masked."""
        clean = {k: _clean(v, EVENT_CHARS) for k, v in payload.items() if v not in (None, "")}
        self.db.insert(
            "events", run_id=run_id, at=now(), kind="audit", message="", type=type, task_id=task_id,
            run_uuid=run_uuid, actor=actor, payload=json.dumps(clean, default=str),
        )  # fmt: skip

    # ---- workflows

    def workflow(
        self, run_id: str, to: Status, *, reason: str = "", actor: str = "forge",
        expect: Status | None = None, recover: bool = False, **values,
    ) -> None:  # fmt: skip
        """Move a workflow. `values` are other columns to write in the same step."""
        reason = _clean(reason, REASON_CHARS)
        with self.db.tx():
            row = self.db.one("SELECT status FROM workflow_runs WHERE id = ?", run_id)
            if row is None:
                raise IllegalTransition(f"no run called {run_id}")
            old = row["status"]
            self._check(
                f"run {run_id}", old, to, expect, WORKFLOW_MOVES, WORKFLOW_RECOVERY if recover else {}
            )
            self.db.update("workflow_runs", run_id, status=to, reason=reason, **values)
            name = WORKFLOW_EVENTS.get(to, f"workflow_{to}")
            if to == Status.RUNNING and old in (Status.DRAFT, Status.READY):
                name = "workflow_started"
            self.event(
                run_id, name, actor=actor, before=old, after=to, reason=reason, recovery=recover or None
            )

    # ---- tasks

    def task(
        self, task_id: int, to: TaskStatus, *, reason: str = "", actor: str = "forge",
        expect: TaskStatus | None = None, run_uuid: str | None = None, recover: bool = False, **values,
    ) -> None:  # fmt: skip
        """Move a task. Running takes the lease for `run_uuid`; only its holder can go on to a result."""
        reason = _clean(reason, REASON_CHARS)
        with self.db.tx():
            row = self.db.one("SELECT * FROM tasks WHERE id = ?", task_id)
            if row is None:
                raise IllegalTransition(f"no task {task_id}")
            old = TaskStatus(row["status"])
            self._check(f"task {row['key']}", old, to, expect, TASK_MOVES, TASK_RECOVERY if recover else {})
            lease = self.db.one("SELECT * FROM task_leases WHERE task_id = ?", task_id)
            if to == TaskStatus.RUNNING:
                self._acquire(row["key"], task_id, run_uuid, lease)
            elif old in TASK_LEASED:
                # Nobody but the holder may touch work in progress, and a result must name its attempt.
                result = to in (TaskStatus.VALIDATING, TaskStatus.SUCCEEDED, TaskStatus.RETRY_WAIT)
                if result or run_uuid or (lease and not self.abandoned(lease)):
                    self._holder(row["key"], lease, run_uuid, result)
            if to not in TASK_LEASED:
                self.db.run("DELETE FROM task_leases WHERE task_id = ?", task_id)
            self.db.update("tasks", task_id, status=to, reason=reason, **values)
            self.event(
                row["run_id"], TASK_EVENTS.get(to, f"task_{to}"), task_id=task_id,
                run_uuid=run_uuid or (lease["run_uuid"] if lease else None), actor=actor, task=row["key"],
                before=old, after=to, reason=reason, failure=values.get("failure"), recovery=recover or None,
            )  # fmt: skip

    def _check(self, what: str, old: str, to: str, expect: str | None, moves: dict, recovery: dict) -> None:
        if expect is not None and old != expect:
            raise IllegalTransition(f"{what} is {old} now, not {expect}")
        if to not in moves[old] and to not in recovery.get(old, ()):
            raise IllegalTransition(f"{what} cannot go from {old} to {to}")

    # ---- leases

    def _acquire(self, key: str, task_id: int, run_uuid: str | None, lease) -> None:
        if not run_uuid:
            raise LeaseLost(f"task {key} cannot run without an attempt")
        if lease and not self.abandoned(lease):
            raise LeaseLost(f"task {key} is held by another attempt")
        at = self.clock()
        self.db.run(
            "INSERT OR REPLACE INTO task_leases (task_id, run_uuid, owner, acquired_at, expires_at) VALUES (?, ?, ?, ?, ?)",
            task_id, run_uuid, self.owner, at, at + self.lease_seconds,
        )  # fmt: skip

    def _holder(self, key: str, lease, run_uuid: str | None, named: bool) -> None:
        other = lease and (run_uuid or named) and lease["run_uuid"] != run_uuid
        if not lease or lease["owner"] != self.owner or other:
            raise LeaseLost(f"task {key} is no longer held by this attempt")

    def abandoned(self, lease) -> bool:
        """An expired lease can be taken over, and so can one whose process has ended."""
        return lease["expires_at"] <= self.clock() or not owner_alive(lease["owner"])

    def renew(self, run_id: str) -> int:
        """Show that this process is still working. Returns how many leases it holds."""
        return self.db.conn.execute(
            """UPDATE task_leases SET expires_at = ? WHERE owner = ?
               AND task_id IN (SELECT id FROM tasks WHERE run_id = ?)""",
            (self.clock() + self.lease_seconds, self.owner, run_id),
        ).rowcount

    def recover_lease(self, task_id: int) -> str:
        """Take over a task whose holder has gone. Returns the attempt it was held for."""
        with self.db.tx():
            lease = self.db.one("SELECT * FROM task_leases WHERE task_id = ?", task_id)
            if lease and lease["owner"] != self.owner and not self.abandoned(lease):
                raise LeaseLost(f"task {task_id} is still being worked on by another process")
            attempt = lease["run_uuid"] if lease else "recovered"
            self.db.run("DELETE FROM task_leases WHERE task_id = ?", task_id)
            self._acquire("", task_id, attempt, None)
            return attempt

    # ---- approvals

    def ask(
        self, run_id: str, kind: str, *, task_id: int | None = None, revision: int | None = None, **payload
    ) -> int:
        """Record a request for the user's decision. Asking again for something else replaces the open request."""
        payload = _clean(payload, REASON_CHARS)
        with self.db.tx():
            same = self.db.one(
                "SELECT * FROM approvals WHERE run_id = ? AND kind = ? AND task_id IS ? AND status = 'pending'",
                run_id, kind, task_id,
            )  # fmt: skip
            if same and same["revision"] == revision and json.loads(same["payload"]) == payload:
                return same["id"]
            if same:
                self.decide(
                    same["id"], ApprovalStatus.CANCELLED, "replaced by a newer request", actor="forge"
                )
            asked = self.db.insert(
                "approvals", run_id=run_id, kind=kind, task_id=task_id, revision=revision,
                payload=json.dumps(payload), created_at=now(),
            )  # fmt: skip
            self.event(run_id, "approval_requested", task_id=task_id, kind=kind, approval=asked, **payload)
            return asked

    def decide(self, approval_id: int, to: ApprovalStatus, comment: str = "", actor: str = "user") -> None:
        with self.db.tx():
            row = self.db.one("SELECT * FROM approvals WHERE id = ?", approval_id)
            if row is None:
                raise IllegalTransition(f"no approval {approval_id}")
            self._check(f"approval {approval_id}", row["status"], to, None, APPROVAL_MOVES, {})
            self.db.update("approvals", approval_id, status=to, comment=comment, decided_at=now())
            self.event(
                row["run_id"], "approval_decided", task_id=row["task_id"], actor=actor, kind=row["kind"],
                approval=approval_id, decision=to, comment=comment,
            )  # fmt: skip

    # ---- gates

    def gate(
        self, run_id: str, gate_type: str, name: str, passed: bool | None, *, task_id: int | None = None,
        run_uuid: str | None = None, detail: str = "", evidence: str = "",
    ) -> None:  # fmt: skip
        """The verdict of a gate on a whole task or change. None means it could not be decided."""
        detail, evidence = redact(detail)[-REASON_CHARS:], redact(evidence)
        with self.db.tx():
            self.db.insert(
                "gate_results", run_id=run_id, task_id=task_id, run_uuid=run_uuid, gate_type=gate_type, name=name,
                passed=passed, detail=detail, evidence=evidence, at=now(),
            )  # fmt: skip
            verdict = {True: "gate_passed", False: "gate_failed", None: "gate_undecided"}[passed]
            self.event(run_id, verdict, task_id=task_id, run_uuid=run_uuid, gate=gate_type, name=name)
