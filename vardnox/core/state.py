"""SQLite task history. A single worker owns all running tasks."""

import sqlite3
import time
from pathlib import Path

from .errors import HINTS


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
