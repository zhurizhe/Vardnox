"""SQLite task history. A single worker owns all running tasks."""

import sqlite3
import time
from pathlib import Path

from .errors import HINTS
from .schedule import advance_due, initial_due


class State:
    def __init__(self, home: Path):
        self.db = sqlite3.connect(home / "tasks/state.sqlite3", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY, task TEXT NOT NULL, due REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued', started REAL, finished REAL,
                result TEXT, error TEXT, error_code TEXT
            )
        """)
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS schedules (
                id INTEGER PRIMARY KEY, task TEXT NOT NULL, kind TEXT NOT NULL,
                spec TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                next_due REAL NOT NULL, last_enqueued REAL, created REAL NOT NULL
            )
        """)
        # Serialize upgrades when two CLI processes open a legacy home together.
        if not self._has_error_code():
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if not self._has_error_code():
                    self.db.execute("ALTER TABLE tasks ADD COLUMN error_code TEXT")

    def _has_error_code(self) -> bool:
        return any(row["name"] == "error_code" for row in self.db.execute("PRAGMA table_info(tasks)"))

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
        row = self.db.execute(
            "SELECT kind, spec FROM schedules WHERE id=? AND enabled=0", (schedule_id,)).fetchone()
        if row is None:
            raise ValueError("Schedule missing or already enabled")
        next_due = initial_due(row["kind"], row["spec"], now)
        self.db.execute(
            "UPDATE schedules SET enabled=1, next_due=? WHERE id=?", (next_due, schedule_id))

    def remove_schedule(self, schedule_id: int) -> None:
        cur = self.db.execute("DELETE FROM schedules WHERE id=?", (schedule_id,))
        if not cur.rowcount:
            raise ValueError("Unknown schedule")

    def materialize(self, now: float) -> list[int]:
        """Turn due schedules into queued tasks. Missed runs collapse into one."""
        created = []
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            rows = self.db.execute("""
                SELECT id, task, kind, spec, next_due FROM schedules
                WHERE enabled=1 AND next_due<=? ORDER BY next_due, id
            """, (now,)).fetchall()
            for row in rows:
                cur = self.db.execute(
                    "INSERT INTO tasks(task, due) VALUES (?, ?)", (row["task"], now))
                created.append(cur.lastrowid)
                next_due = advance_due(row["kind"], row["spec"], row["next_due"], now)
                self.db.execute(
                    "UPDATE schedules SET last_enqueued=?, next_due=? WHERE id=?",
                    (now, next_due, row["id"]),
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
