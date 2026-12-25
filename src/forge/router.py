"""Pick engines for an agent: preferred first, skipping any that cannot do the job now."""

from datetime import UTC, datetime, timedelta

from .adapters import Adapter
from .db import DB
from .registry import Agent


class Router:
    def __init__(self, db: DB, adapters: dict[str, Adapter], cooldown_minutes: int):
        self.db, self.adapters, self.cooldown = db, adapters, cooldown_minutes

    def cooling(self, engine: str) -> bool:
        since = datetime.now(UTC) - timedelta(minutes=self.cooldown)
        row = self.db.one(
            "SELECT 1 FROM agent_runs WHERE engine = ? AND error_kind = 'quota' AND ended_at > ?",
            engine, since.isoformat(timespec="seconds"),
        )  # fmt: skip
        return row is not None

    def candidates(self, agent: Agent, avoid: set[str] = frozenset()) -> tuple[list[Adapter], list[str]]:
        """Usable engines in order, and why the others were skipped. `avoid` sorts last."""
        usable, skipped = [], []
        for name in agent.engines:
            adapter = self.adapters.get(name)
            if adapter is None or not adapter.config.enabled:
                skipped.append(f"{name}: disabled")
            elif agent.writes and not adapter.can_write:
                skipped.append(f"{name}: read-only engine")
            elif adapter.executable() is None:
                skipped.append(f"{name}: not installed")
            elif self.cooling(name):
                skipped.append(f"{name}: quota reached recently")
            else:
                usable.append(adapter)
        return sorted(usable, key=lambda a: a.name in avoid), skipped
