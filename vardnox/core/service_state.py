"""Durable service presence for the worker and Slack bridge.

The status command must explain what is happening even when the worker is not
running, so presence is stored in SQLite rather than in memory. A heartbeat
older than ``STALE_AFTER`` seconds is reported as stale; a clock rollback or
conflicting evidence is reported as unknown instead of pretending to be fresh.
"""

import sqlite3
import threading
from pathlib import Path
import time
import uuid

STALE_AFTER = 15


def new_generation() -> str:
    return uuid.uuid4().hex


def _table_exists(db, name: str) -> bool:
    try:
        return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                          (name,)).fetchone() is not None
    except sqlite3.Error:
        return False


def record(db, role: str, generation: str, *, now: float | None = None,
           pid: int | None = None, state: str = "running", current_task=None,
           task_started=None, task_deadline=None, progress=None, connection=None,
           reason=None) -> None:
    """Create or replace one role's presence row (caller owns the transaction)."""
    now = time.time() if now is None else now
    if not _table_exists(db, "service_status"):
        return
    db.execute("""INSERT INTO service_status
        (role,generation,pid,started,heartbeat,state,current_task,task_started,
         task_deadline,progress,progress_changed,connection,reason,updated)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(role) DO UPDATE SET generation=excluded.generation,pid=excluded.pid,
            started=excluded.started,heartbeat=excluded.heartbeat,state=excluded.state,
            current_task=excluded.current_task,task_started=excluded.task_started,
            task_deadline=excluded.task_deadline,progress=excluded.progress,
            progress_changed=excluded.progress_changed,connection=excluded.connection,
            reason=excluded.reason,updated=excluded.updated""", (
        role, generation, pid, now, now, state, current_task, task_started,
        task_deadline, progress, now if progress else None, connection, reason, now))


def heartbeat(db, role: str, generation: str, *, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    if not _table_exists(db, "service_status"):
        return False
    cur = db.execute("""UPDATE service_status SET heartbeat=?,updated=?
        WHERE role=? AND generation=? AND state='running'""", (now, now, role, generation))
    return bool(cur.rowcount)


def set_task(db, generation: str, task_id, deadline, progress: str, *,
             now: float | None = None) -> None:
    now = time.time() if now is None else now
    if not _table_exists(db, "service_status"):
        return
    db.execute("""UPDATE service_status SET current_task=?,task_started=?,task_deadline=?,
        progress=?,progress_changed=?,heartbeat=?,updated=?
        WHERE role IN ('worker','worker-chat','worker-research') AND generation=? AND state='running'""",
               (task_id, now, deadline, progress, now, now, now, generation))


def clear_task(db, generation: str, *, now: float | None = None) -> None:
    now = time.time() if now is None else now
    if not _table_exists(db, "service_status"):
        return
    db.execute("""UPDATE service_status SET current_task=NULL,task_started=NULL,
        task_deadline=NULL,progress=NULL,progress_changed=NULL,heartbeat=?,updated=?
        WHERE role IN ('worker','worker-chat','worker-research') AND generation=? AND state='running'""", (now, now, generation))


def update_progress(db, task_id: int, progress: str, *, now: float | None = None) -> None:
    now = time.time() if now is None else now
    if not _table_exists(db, "service_status"):
        return
    db.execute("""UPDATE service_status SET progress=?,progress_changed=?,updated=?
        WHERE role IN ('worker','worker-chat','worker-research') AND current_task=? AND state='running'""",
               (progress, now, now, task_id))


def mark_stopped(db, role: str, generation: str, *, reason: str | None = None,
                 now: float | None = None) -> None:
    now = time.time() if now is None else now
    if not _table_exists(db, "service_status"):
        return
    db.execute("""UPDATE service_status SET state='stopped',heartbeat=?,reason=?,
        current_task=NULL,task_started=NULL,task_deadline=NULL,updated=?
        WHERE role=? AND generation=?""", (now, reason, now, role, generation))


def set_connection(db, role: str, generation: str, connection: str, *,
                   now: float | None = None, reason: str | None = None) -> None:
    now = time.time() if now is None else now
    if not _table_exists(db, "service_status"):
        return
    db.execute("""UPDATE service_status SET connection=?,heartbeat=?,reason=?,updated=?
        WHERE role=? AND generation=?""", (connection, now, reason, now, role, generation))


def snapshot(db, role: str, now: float | None = None, *,
             stale_after: float = STALE_AFTER) -> dict:
    """Return a safe, read-only view of one role's presence."""
    now = time.time() if now is None else now
    result = {"role": role, "status": "unknown", "heartbeat_age": None,
              "generation": None, "started": None, "state": None, "current_task": None,
              "task_started": None, "task_deadline": None, "progress": None,
              "connection": None, "reason": None, "overdue": False}
    if not _table_exists(db, "service_status"):
        return result
    try:
        row = db.execute("SELECT * FROM service_status WHERE role=?", (role,)).fetchone()
    except sqlite3.Error:
        return result
    if row is None:
        return result
    row = dict(row)
    result.update({
        "generation": row["generation"], "started": row["started"], "state": row["state"],
        "current_task": row["current_task"], "task_started": row["task_started"],
        "task_deadline": row["task_deadline"], "progress": row["progress"],
        "connection": row["connection"], "reason": row["reason"],
    })
    age = now - row["heartbeat"]
    result["heartbeat_age"] = age
    if row["heartbeat"] > now + 5:
        # Evidence from the future: clock rollback or conflicting writers.
        result["status"] = "unknown"
        return result
    if row["state"] == "stopped":
        result["status"] = "stopped"
    elif age > stale_after:
        result["status"] = "stale"
    else:
        result["status"] = "running"
    if (result["status"] == "running" and row["task_deadline"] is not None
            and now > row["task_deadline"]):
        # A live heartbeat never extends the task's own deadline.
        result["overdue"] = True
    return result


def worker_snapshot(db, now: float | None = None, *, role=None) -> dict:
    return snapshot(db, "worker" if role is None else "worker-" + role, now)


def bridge_snapshot(db, now: float | None = None) -> dict:
    return snapshot(db, "bridge", now)


class Heartbeat:
    """Independent heartbeat so a long model call does not look stale."""

    def __init__(self, home: Path, generation: str, interval: float = 5.0, *, database=None, role="worker"):
        self.path = database or home / "tasks/state.sqlite3"
        self.role = role
        self.generation = generation
        self.interval = interval
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True,
                                       name="vardnox-heartbeat")

    def start(self) -> None:
        self.thread.start()

    def _run(self) -> None:
        while not self.stop.wait(self.interval):
            try:
                db = sqlite3.connect(self.path, timeout=2.0, isolation_level=None)
                try:
                    now = time.time()
                    db.execute("""UPDATE service_status SET heartbeat=?,updated=?
                        WHERE role=? AND generation=? AND state='running'""",
                               (now, now, self.role, self.generation))
                finally:
                    db.close()
            except sqlite3.Error:
                pass

    def close(self) -> None:
        self.stop.set()
        self.thread.join(timeout=0.5)
