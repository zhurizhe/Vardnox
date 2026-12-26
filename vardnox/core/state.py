"""SQLite task history. A single worker owns all running tasks."""

import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .errors import HINTS
from .schedule import advance_due, initial_due


class State:
    def __init__(self, home: Path):
        self.db = sqlite3.connect(home / "tasks/state.sqlite3", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        if self.db.execute("PRAGMA user_version").fetchone()[0] == 0:
            # Two CLI processes may open an old home at the same time.
            with self.write_transaction():
                if self.db.execute("PRAGMA user_version").fetchone()[0] == 0:
                    self._initialize_schema()

    @contextmanager
    def write_transaction(self):
        """Nested operations join the caller's transaction without committing it."""
        if self.db.in_transaction:
            yield
            return
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def _initialize_schema(self) -> None:
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY, task TEXT NOT NULL, due REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued', started REAL, finished REAL,
                result TEXT, error TEXT, error_code TEXT, schedule_id INTEGER
            )
        """)
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(tasks)")}
        if "error_code" not in columns:
            self.db.execute("ALTER TABLE tasks ADD COLUMN error_code TEXT")
        if "schedule_id" not in columns:
            # Old jobs have no reliable provenance. Never guess from prompt text.
            self.db.execute("ALTER TABLE tasks ADD COLUMN schedule_id INTEGER")
        self.db.execute("""
            CREATE UNIQUE INDEX one_queued_per_schedule ON tasks(schedule_id)
            WHERE status='queued' AND schedule_id IS NOT NULL
        """)

        # A removed rule's ID must never be reused while its jobs survive.
        legacy = self.db.execute("PRAGMA table_info(schedules)").fetchone() is not None
        if legacy:
            self.db.execute("ALTER TABLE schedules RENAME TO schedules_old")
        self.db.execute("""
            CREATE TABLE schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT, task TEXT NOT NULL, kind TEXT NOT NULL,
                spec TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                next_due REAL NOT NULL, last_enqueued REAL, created REAL NOT NULL, last_error TEXT
            )
        """)
        if legacy:
            self.db.execute("""
                INSERT INTO schedules(id,task,kind,spec,enabled,next_due,last_enqueued,created)
                SELECT id,task,kind,spec,enabled,next_due,last_enqueued,created FROM schedules_old
            """)
            self.db.execute("DROP TABLE schedules_old")
        self.db.execute("PRAGMA user_version=1")

    def enqueue(self, task: str, due: float) -> int:
        if not task.strip():
            raise ValueError("Empty task")
        cur = self.db.execute("INSERT INTO tasks(task, due) VALUES (?, ?)", (task, due))
        return cur.lastrowid

    def cancel(self, task_id: int) -> None:
        cur = self.db.execute("""
            UPDATE tasks SET status='cancelled', finished=?
            WHERE id=? AND status='queued'
        """, (time.time(), task_id))
        if not cur.rowcount:
            raise ValueError("Task missing or no longer queued")

    def add_schedule(self, task: str, kind: str, spec: str, next_due: float) -> int:
        if not task.strip():
            raise ValueError("Empty task")
        cur = self.db.execute(
            "INSERT INTO schedules(task, kind, spec, next_due, created) VALUES (?, ?, ?, ?, ?)",
            (task, kind, spec, next_due, time.time()),
        )
        return cur.lastrowid

    def list_schedules(self) -> list[dict]:
        rows = self.db.execute("SELECT * FROM schedules ORDER BY id")
        return [{**dict(row), "enabled": bool(row["enabled"])} for row in rows]

    def pause_schedule(self, schedule_id: int) -> None:
        cur = self.db.execute(
            "UPDATE schedules SET enabled=0 WHERE id=? AND enabled=1", (schedule_id,))
        if not cur.rowcount:
            raise ValueError("Schedule missing or already paused")

    def resume_schedule(self, schedule_id: int, now: float) -> None:
        with self.write_transaction():
            row = self.db.execute(
                "SELECT kind, spec FROM schedules WHERE id=? AND enabled=0", (schedule_id,)).fetchone()
            if row is None:
                raise ValueError("Schedule missing or already enabled")
            next_due = initial_due(row["kind"], row["spec"], now)
            self.db.execute("UPDATE schedules SET enabled=1, next_due=?, last_error=NULL WHERE id=?",
                            (next_due, schedule_id))

    def remove_schedule(self, schedule_id: int) -> None:
        cur = self.db.execute("DELETE FROM schedules WHERE id=?", (schedule_id,))
        if not cur.rowcount:
            raise ValueError("Unknown schedule")

    def materialize(self, now: float) -> list[int]:
        """Keep at most one queued task per rule, advancing even when coalesced."""
        created = []
        with self.write_transaction():
            rows = self.db.execute("""
                SELECT id, task, kind, spec, next_due FROM schedules
                WHERE enabled=1 AND next_due<=? ORDER BY next_due, id
            """, (now,)).fetchall()
            for row in rows:
                try:
                    next_due = advance_due(row["kind"], row["spec"], row["next_due"], now)
                except (ValueError, OverflowError, OSError) as exc:
                    self.db.execute("UPDATE schedules SET enabled=0, last_error=? WHERE id=?",
                                    (str(exc), row["id"]))
                    continue
                cur = self.db.execute("""
                    INSERT INTO tasks(task, due, schedule_id) VALUES (?, ?, ?)
                    ON CONFLICT(schedule_id) WHERE status='queued' AND schedule_id IS NOT NULL
                    DO NOTHING
                """, (row["task"], now, row["id"]))
                if cur.rowcount:
                    created.append(cur.lastrowid)
                self.db.execute(
                    "UPDATE schedules SET last_enqueued=COALESCE(?, last_enqueued), next_due=? WHERE id=?",
                    (now if cur.rowcount else None, next_due, row["id"]),
                )
        return created

    def claim(self, now: float) -> sqlite3.Row | None:
        return self.db.execute("""
            UPDATE tasks SET status='running', started=?
            WHERE id=(SELECT id FROM tasks WHERE status='queued' AND due<=?
                      ORDER BY due, id LIMIT 1)
            RETURNING id, task
        """, (now, now)).fetchone()

    def finish(self, task_id: int, status: str, *, result=None, error=None, error_code=None) -> None:
        self.db.execute("""
            UPDATE tasks SET status=?, finished=?, result=?, error=?, error_code=?
            WHERE id=? AND status='running'
        """, (status, time.time(), result, error, error_code, task_id))

    def recover(self) -> None:
        self.db.execute("""
            UPDATE tasks SET status='interrupted', finished=?, error='Worker stopped',
                             error_code='interrupted'
            WHERE status='running'
        """, (time.time(),))

    def status(self, task_id: int | None):
        if task_id is None:
            rows = self.db.execute("""
                SELECT id, status, due FROM tasks
                WHERE status IN ('queued', 'running')
                   OR id IN (SELECT id FROM tasks ORDER BY id DESC LIMIT 30)
                ORDER BY id DESC
            """)
            return [dict(row) for row in rows]
        row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise ValueError("Unknown task")
        return {**row, "hint": HINTS.get(row["error_code"])}
