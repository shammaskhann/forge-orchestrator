"""SQLite storage. This is the only record of workflow state."""

import sqlite3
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
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    def _migrate(self) -> None:
        done = self.conn.execute("PRAGMA user_version").fetchone()[0]
        for file in sorted((Path(__file__).parent / "migrations").glob("*.sql")):
            number = int(file.name.split("_")[0])
            if number > done:
                sql = file.read_text("utf-8")
                self.conn.executescript(f"BEGIN IMMEDIATE;\n{sql}\nPRAGMA user_version={number};\nCOMMIT;")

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
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")

    def __exit__(self, exc_type, *_):
        self.conn.execute("ROLLBACK" if exc_type else "COMMIT")
