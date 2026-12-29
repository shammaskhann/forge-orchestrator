"""SQLite storage. This is the only record of workflow state."""

import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class DB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        # Autocommit; multi-statement changes use `with db.tx()`.
        self.conn = sqlite3.connect(path, isolation_level=None, timeout=30)
        self.conn.row_factory = sqlite3.Row
        try:
            self._use_wal()
            self.conn.execute("PRAGMA foreign_keys=ON")
            self._migrate()
        except BaseException:
            self.conn.close()  # a leaked connection would keep its lock
            raise

    def _use_wal(self) -> None:
        """Switching a new file to WAL can fail at once when another connection does the same."""
        for left in reversed(range(50)):
            try:
                self.conn.execute("PRAGMA journal_mode=WAL")
                return
            except sqlite3.OperationalError:
                if not left:
                    raise
                time.sleep(0.1)

    def _migrate(self) -> None:
        done = self._version()
        for file in sorted((Path(__file__).parent / "migrations").glob("*.sql")):
            number = int(file.name.split("_")[0])
            if number > done:
                sql = file.read_text("utf-8")
                try:
                    self.conn.executescript(
                        f"BEGIN IMMEDIATE;\n{sql}\nPRAGMA user_version={number};\nCOMMIT;"
                    )
                except sqlite3.OperationalError:
                    if self.conn.in_transaction:
                        self.conn.execute("ROLLBACK")
                    if self._version() < number:  # otherwise another connection applied it first
                        raise

    def _version(self) -> int:
        return self.conn.execute("PRAGMA user_version").fetchone()[0]

    def close(self) -> None:
        self.conn.close()

    def tx(self) -> "_Tx":
        return _Tx(self.conn)

    def one(self, sql: str, *args) -> sqlite3.Row | None:
        return self.conn.execute(sql, args).fetchone()

    def all(self, sql: str, *args) -> list[sqlite3.Row]:
        return self.conn.execute(sql, args).fetchall()

    def run(self, sql: str, *args) -> int:
        return self.conn.execute(sql, args).lastrowid

    # Table and column names below come from FORGE code, never from input.
    def insert(self, table: str, **values) -> int:
        cols, marks = ", ".join(values), ", ".join("?" * len(values))
        return self.run(f"INSERT INTO {table} ({cols}) VALUES ({marks})", *values.values())

    def update(self, table: str, row_id, **values) -> None:
        if table == "workflow_runs":
            values["updated_at"] = now()
        sets = ", ".join(f"{c} = ?" for c in values)
        self.run(f"UPDATE {table} SET {sets} WHERE id = ?", *values.values(), row_id)

    def event(self, run_id: str | None, kind: str, message: str) -> None:
        self.insert("events", run_id=run_id, at=now(), kind=kind, message=message)


class _Tx:
    """A transaction. One inside another is a savepoint, so a step can be used alone or as part of a larger one."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self):
        self.inner = self.conn.in_transaction
        self.conn.execute("SAVEPOINT step" if self.inner else "BEGIN IMMEDIATE")

    def __exit__(self, exc_type, *_):
        if self.inner:
            if exc_type:
                self.conn.execute("ROLLBACK TO step")
            self.conn.execute("RELEASE step")
        else:
            self.conn.execute("ROLLBACK" if exc_type else "COMMIT")
