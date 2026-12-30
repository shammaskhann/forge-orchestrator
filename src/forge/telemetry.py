"""What happened in every attempt, kept in SQLite so it survives a restart.

Text is redacted and bounded before it is stored. Full output stays in the log files.
"""

import json
import os
import time
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from uuid import UUID

from .config import home
from .contract import (
    ErrorCategory,
    EventType,
    ExecutionError,
    ExecutionEvent,
    ExecutionRequest,
    ExecutionResult,
    GateResult,
    ResultStatus,
    RunState,
    sha256,
)
from .db import DB, now

TERMINAL = (RunState.SUCCEEDED, RunState.FAILED, RunState.TIMED_OUT, RunState.CANCELLED)
# A run only moves forward through this order, and never leaves a terminal state.
ORDER = [s for s in RunState if s not in TERMINAL]
STATE_AFTER = {
    EventType.RUN_CREATED: RunState.CREATED,
    EventType.RUN_VALIDATED: RunState.VALIDATING,
    EventType.RUN_QUEUED: RunState.QUEUED,
    EventType.PROCESS_STARTED: RunState.RUNNING,
    EventType.PROCESS_OUTPUT: RunState.RUNNING,
    EventType.PROCESS_COMPLETED: RunState.COLLECTING,
    EventType.ARTIFACT_DISCOVERED: RunState.COLLECTING,
    EventType.RESULT_VALIDATION_FAILED: RunState.VALIDATING_RESULT,
    EventType.RUN_SUCCEEDED: RunState.SUCCEEDED,
    EventType.RUN_FAILED: RunState.FAILED,
    EventType.RUN_TIMED_OUT: RunState.TIMED_OUT,
    EventType.RUN_CANCELLED: RunState.CANCELLED,
}
OUTPUT_CHARS, TEXT_CHARS, DECISION_CHARS = 20_000, 4_000, 1_000
STRUCTURED_CHARS, EVENT_CHARS = 200_000, 8_000


def _text(text: str, limit: int = TEXT_CHARS) -> str:
    """Redact first, so a secret cut in half by the limit cannot slip through. The end is kept."""
    from .context import redact

    return redact(text)[-limit:]


def _deep(value, limit: int):
    if isinstance(value, str):
        return _text(value, limit)
    if isinstance(value, dict):
        return {_text(str(k)): _deep(v, limit) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_deep(v, limit) for v in value]
    return value


def _bounded(value, limit: int, total: int):
    """Redacted JSON data, replaced by a marker when it is too big to keep."""
    clean = _deep(value, limit)
    return clean if len(json.dumps(clean, default=str)) <= total else {"truncated": True}


def _normalise(result: ExecutionResult, gates: list[GateResult]) -> ExecutionResult:
    """A result that failed a gate is a failed result, whatever the engine said."""
    failed = next((g for g in gates if g.passed is False), None)
    update: dict = {}
    if failed and result.ok:
        category = failed.category or ErrorCategory.ENGINE
        update = {
            "status": ResultStatus.FAILED,
            "error": ExecutionError(category=category, message=failed.detail),
        }
    result = result.model_copy(update=update)
    error = result.error and result.error.model_copy(update={"message": _text(result.error.message)})
    return result.model_copy(
        update={
            "summary": _text(result.summary),
            "assistant_output": _text(result.assistant_output, OUTPUT_CHARS),
            "structured_output": _bounded(result.structured_output, OUTPUT_CHARS, STRUCTURED_CHARS),
            "error": error,
        }
    )


class RunRepository:
    def __init__(self, db: DB):
        self.db = db

    def create(
        self,
        request: ExecutionRequest,
        *,
        stage: str,
        task_row_id: int | None,
        model: str | None,
        log_dir: str,
        context_tokens: int | None,
        workflow_run_id: str,
        context_id: str | None = None,
        context_hash: str | None = None,
        agent_version: str | None = None,
        agent_hash: str | None = None,
        writes: str | None = None,
    ) -> int:
        stamp = now()
        # Attempts of a task are counted, and each points to the one before it. Steps without a task go by stage.
        earlier = self.db.all(
            "SELECT uuid FROM agent_runs WHERE run_id = ? AND task_id IS ? AND (task_id IS NOT NULL OR stage = ?) "
            "ORDER BY id DESC",
            workflow_run_id, task_row_id, stage,
        )  # fmt: skip
        return self.db.insert(
            "agent_runs", run_id=workflow_run_id, task_id=task_row_id, stage=stage, agent=request.agent_id,
            engine=request.engine, model=model, status="running", log_dir=log_dir, started_at=stamp,
            queued_at=stamp, uuid=str(request.run_id), state=RunState.CREATED,
            correlation_id=request.metadata.correlation_id or workflow_run_id,
            idempotency_key=request.metadata.idempotency_key or None,
            prompt_hash=sha256(request.prompt), context_tokens=context_tokens,
            context_id=context_id, context_hash=context_hash, agent_version=agent_version,
            agent_hash=agent_hash, cwd=str(request.working_directory), writes=writes, attempt=len(earlier) + 1, previous_uuid=earlier[0]["uuid"] if earlier else None,
        )  # fmt: skip

    def record(self, event: ExecutionEvent) -> None:
        uuid = str(event.run_id)
        self._store(uuid, event)
        if state := STATE_AFTER.get(event.type):
            earlier = ORDER if state in TERMINAL else ORDER[: ORDER.index(state) + 1]
            marks = ", ".join("?" * len(earlier))
            # One guarded statement, so a late event can never move a finished run.
            self.db.run(
                f"UPDATE agent_runs SET state = ? WHERE uuid = ? AND state IN ({marks})",
                state, uuid, *earlier,
            )  # fmt: skip
        if event.type == EventType.PROCESS_STARTED:
            values = {"pid": event.data.get("pid"), "pid_started": event.data.get("started")}
            if log_dir := event.data.get("log_dir"):
                values["log_dir"] = str(log_dir)
            sets = ", ".join(f"{c} = ?" for c in values)
            self.db.run(f"UPDATE agent_runs SET {sets} WHERE uuid = ?", *values.values(), uuid)

    def _store(self, uuid: str, event: ExecutionEvent) -> None:
        """Output events are frequent, so each run keeps one row with the latest facts and a count."""
        data = _bounded(event.data, TEXT_CHARS // 2, EVENT_CHARS)
        if event.type == EventType.PROCESS_OUTPUT:
            last = self.db.one(
                "SELECT id, data FROM execution_events WHERE run_uuid = ? AND type = ?", uuid, event.type
            )
            data["count"] = json.loads(last["data"])["count"] + 1 if last else 1
            if last:
                self.db.update(
                    "execution_events", last["id"], at=event.timestamp.isoformat(), data=json.dumps(data)
                )
                return
        row = self.db.one("SELECT run_id FROM agent_runs WHERE uuid = ?", uuid)
        self.db.insert(
            "execution_events", run_uuid=uuid, run_id=row["run_id"] if row else None,
            task_id=event.task_id, engine=event.engine, type=event.type,
            correlation_id=event.correlation_id, at=event.timestamp.isoformat(), data=json.dumps(data, default=str),
        )  # fmt: skip

    def finish(self, result: ExecutionResult, gates: list[GateResult], decision: str = "") -> None:
        """The final word on an attempt, after the gates. A second call changes nothing."""
        uuid = str(result.run_id)
        if not self.db.one("SELECT 1 FROM agent_runs WHERE uuid = ?", uuid):
            raise ValueError(f"no execution {uuid}")
        result = _normalise(result, gates)
        clean_gates = [g.model_copy(update={"detail": _text(g.detail)}) for g in gates]
        error = result.error
        kind = error.category if error else None
        if kind is None and not result.ok:
            kind = {
                ResultStatus.TIMED_OUT: ErrorCategory.TIMEOUT,
                ResultStatus.CANCELLED: ErrorCategory.CANCELLED,
            }.get(result.status, ErrorCategory.ENGINE)
        files = [f.path for f in result.changed_files]
        self.db.run(
            """UPDATE agent_runs SET status = ?, state = ?, error_kind = ?, error = ?, exit_code = ?,
                 retry_after_seconds = ?, peak_mb = ?, usage = ?, changed_files = ?, result = ?, gates = ?,
                 decision = ?, ended_at = ? WHERE uuid = ? AND result IS NULL""",
            "succeeded" if result.ok else "failed",
            result.status,  # ResultStatus values are also the terminal RunState values
            kind,
            error.message if error else None,
            result.exit_code,
            error.retry_after_seconds if error else None,
            result.peak_mb,
            result.usage.model_dump_json(),
            json.dumps(files) if files else None,
            result.model_dump_json(),
            json.dumps([g.model_dump(mode="json") for g in clean_gates]),
            _text(decision, DECISION_CHARS),
            now(),
            uuid,
        )

    def get(self, run_uuid: UUID | str) -> ExecutionResult | None:
        row = self.db.one("SELECT result FROM agent_runs WHERE uuid = ?", str(run_uuid))
        return ExecutionResult.model_validate_json(row["result"]) if row and row["result"] else None

    def events(self, run_uuid: UUID | str) -> list[ExecutionEvent]:
        rows = self.db.all("SELECT * FROM execution_events WHERE run_uuid = ? ORDER BY id", str(run_uuid))
        return [
            ExecutionEvent(
                timestamp=r["at"],
                run_id=r["run_uuid"],
                task_id=r["task_id"],
                engine=r["engine"],
                type=r["type"],
                correlation_id=r["correlation_id"],
                data=json.loads(r["data"]),
            )  # fmt: skip
            for r in rows
        ]

    # ---- metrics

    def metrics(self, workflow_run_id: str | None = None) -> dict:
        """Totals per engine and overall. None means nobody reported it, which is not zero.

        A piece of work is one idempotency_key in one workflow run; rows without a key (from before
        this table had them) count as attempts only. An engine's retry ratio covers the pieces it
        touched, and its first-attempt acceptance the pieces it was tried on first.
        """
        where = ("WHERE run_id = ?", (workflow_run_id,)) if workflow_run_id else ("", ())
        rows = self.db.all(f"SELECT * FROM agent_runs {where[0]} ORDER BY id", *where[1])
        pieces: dict[tuple, list] = {}
        for r in rows:
            if r["idempotency_key"]:
                pieces.setdefault((r["run_id"], r["idempotency_key"]), []).append(r)
        engines = {}
        for name in sorted({r["engine"] for r in rows}):
            mine = [r for r in rows if r["engine"] == name]
            touched = [p for p in pieces.values() if any(r["engine"] == name for r in p)]
            firsts = [p[0] for p in pieces.values() if p[0]["engine"] == name]
            engines[name] = _summary(mine, touched, firsts)
        everything = list(pieces.values())
        return {"overall": _summary(rows, everything, [p[0] for p in everything]), "engines": engines}

    # ---- log retention

    def prune_logs(self, folder: Path, keep_days: int, max_total_mb: int) -> list[Path]:
        """Delete old attempt logs of delivered or cancelled runs, oldest first. Returns what went.

        `max_total_mb` limits those prunable logs; reports, patches and unfinished runs do not count.
        """
        root = (home() / "runs").resolve()
        folder = Path(folder).resolve()
        if not folder.is_relative_to(root):
            raise ValueError(f"{folder} is not inside {root}")
        rows = self.db.all("SELECT id FROM workflow_runs WHERE status IN ('delivered', 'cancelled')")
        done = {r["id"] for r in rows}
        logs = sorted(_logs(root, folder, done), key=lambda item: item[1].st_mtime)
        total, removed = sum(stat.st_size for _, stat in logs), []
        oldest_kept = time.time() - keep_days * 86400
        for path, stat in logs:
            if stat.st_mtime >= oldest_kept and total <= max_total_mb * 2**20:
                break
            try:
                path.unlink()
            except OSError:
                continue  # still open somewhere; the next run of this will get it
            total -= stat.st_size
            removed.append(path)
        return removed


def _is_log(name: str) -> bool:
    stem, _, ending = name.rpartition(".")
    streams = ending in ("in", "out", "err")
    return name == "agy.log" or (streams and (stem == "agent" or stem.startswith("check-")))


def _is_link(path: str) -> bool:
    return os.path.islink(path) or os.path.isjunction(path)


def _logs(root: Path, folder: Path, done: set[str]) -> Iterator[tuple[Path, os.stat_result]]:
    """Log files at runs/<finished run>/<attempt or check folder>/<file>, never through a link."""
    for here, dirs, files in os.walk(folder):
        # os.walk would follow a Windows junction, so links are removed by hand.
        dirs[:] = [d for d in dirs if not _is_link(os.path.join(here, d))]
        parts = Path(here).relative_to(root).parts
        if len(parts) != 2 or parts[0] not in done or parts[1] == "attachments":
            continue
        for name in files:
            path = Path(here) / name
            if _is_log(name) and not _is_link(str(path)):
                yield path, path.stat()


def _tokens(usages: list[dict]) -> dict:
    """Sum each count over the attempts that measured it, and say how many did not."""
    old_names = {"cached_tokens": "cache_read_input_tokens"}  # rows written before Usage existed
    out = {}
    for name in ("input_tokens", "output_tokens", "cached_tokens"):
        values = []
        for u in usages:
            value = u.get(name, u.get(old_names.get(name)))
            if value is not None and u.get("usage_source") != "estimated":
                values.append(value)
        out[name] = {"total": sum(values) if values else None, "unreported": len(usages) - len(values)}
    return out


def _seconds(row) -> float | None:
    if row["result"]:
        return json.loads(row["result"])["timing"]["duration_ms"] / 1000
    if not row["ended_at"]:
        return None
    return (
        datetime.fromisoformat(row["ended_at"]) - datetime.fromisoformat(row["started_at"])
    ).total_seconds()


def _ratio(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def _summary(rows: list, pieces: list, firsts: list) -> dict:
    finished = [r for r in firsts if r["status"] in ("succeeded", "failed")]
    estimates = [r["context_tokens"] for r in rows if r["context_tokens"] is not None]
    seconds, by_error = [], {}
    for r in rows:
        if (spent := _seconds(r)) is None:
            continue
        seconds.append(spent)
        if r["error_kind"]:
            by_error[r["error_kind"]] = by_error.get(r["error_kind"], 0) + spent
    return {
        "attempts": len(rows),
        "succeeded": sum(r["status"] == "succeeded" for r in rows),
        "pieces": len(pieces),
        "retry_ratio": _ratio(sum(len(p) > 1 for p in pieces), len(pieces)),
        "first_attempt_acceptance": _ratio(sum(r["status"] == "succeeded" for r in finished), len(finished)),
        "tokens": _tokens([json.loads(r["usage"] or "{}") for r in rows]),
        "estimated_context_tokens": sum(estimates) if estimates else None,
        "wall_seconds": sum(seconds) if seconds else None,
        "seconds_by_error": by_error,
    }
