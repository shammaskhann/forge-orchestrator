"""Pick engines for an agent: preferred first, skipping any that cannot do the job now."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .adapters import Adapter
from .db import DB, now
from .registry import Agent


@dataclass(frozen=True)
class RouteChoice:
    """One engine of an agent and why it can or cannot be used now."""

    engine: str
    eligible: bool
    reason: str


class Router:
    def __init__(
        self,
        db: DB,
        adapters: dict[str, Adapter],
        cooldown_minutes: int,
        off: Callable[[int | None], dict[str, str]] = lambda project_id: {},
    ):
        """`off` names the engines that may not be used for a project, and why."""
        self.db, self.adapters, self.cooldown, self.off = db, adapters, cooldown_minutes, off

    def cooling(self, engine: str) -> bool:
        """After a rate limit, wait as long as the provider said, or else the configured cooldown."""
        row = self.db.one(
            "SELECT * FROM agent_runs WHERE engine = ? AND error_kind IN ('rate_limit', 'quota') "
            "AND ended_at IS NOT NULL ORDER BY ended_at DESC, id DESC LIMIT 1",
            engine,
        )
        if row is None:
            return False
        # The column is added by a later migration.
        said = row["retry_after_seconds"] if "retry_after_seconds" in row.keys() else None
        wait = timedelta(minutes=self.cooldown) if said is None else timedelta(seconds=said)
        return datetime.now(UTC) < datetime.fromisoformat(row["ended_at"]) + wait

    def _blocker(self, agent: Agent, name: str, off: dict[str, str]) -> str | None:
        adapter = self.adapters.get(name)
        if adapter is None or not adapter.config.enabled:
            return "disabled"
        if why := off.get(name):
            return why
        if agent.writes and not adapter.can_write:
            return "read-only engine"
        if adapter.executable() is None:
            return "not installed"
        if self.cooling(name):
            return "rate limit reached recently"
        return None

    def explain(
        self, agent: Agent, avoid: set[str] = frozenset(), project_id: int | None = None
    ) -> list[RouteChoice]:
        """Every engine of the agent in the order it would be tried. `avoid` sorts last."""
        choices, off = [], self.off(project_id)
        for place, name in enumerate(agent.engines):
            blocker = self._blocker(agent, name, off)
            role = "preferred" if place == 0 else "fallback"
            if name in avoid:
                role += ", tried last because it did the work under review"
            choices.append(RouteChoice(name, blocker is None, blocker or role))
        return sorted(choices, key=lambda c: c.engine in avoid)

    def candidates(
        self, agent: Agent, avoid: set[str] = frozenset(), project_id: int | None = None
    ) -> tuple[list[Adapter], list[str]]:
        """Usable engines in order, and why the others were skipped."""
        return self.usable(self.explain(agent, avoid, project_id))

    def usable(self, choices: list[RouteChoice]) -> tuple[list[Adapter], list[str]]:
        usable = [self.adapters[c.engine] for c in choices if c.eligible]
        return usable, [f"{c.engine}: {c.reason}" for c in choices if not c.eligible]

    def record(
        self,
        choices: list[RouteChoice],
        agent: Agent,
        run_id: str,
        task_id: int | None,
        chosen: str,
        tried: list,
    ) -> None:
        """Keep why this engine got the work and the others did not."""
        failed = dict(tried)
        self.db.insert(
            "routing_decisions", run_id=run_id, task_id=task_id, chosen=chosen,
            needs=json.dumps({"agent": agent.id, "work": agent.profile, "writes": agent.writes}),
            fallback_from=tried[-1][0] if tried else None, at=now(),
            candidates=json.dumps([
                {
                    "id": c.engine, "kind": "agent_runtime", "eligible": c.eligible and c.engine not in failed,
                    "reason": f"it failed: {failed[c.engine]}" if c.engine in failed else c.reason,
                }
                for c in choices
            ]),
        )  # fmt: skip
