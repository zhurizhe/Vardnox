"""Durable delivery outbox helpers shared by the Slack bridge.

Every externally visible message (query answer, receipt, progress, terminal
reply, reconciliation prompt) has its own row. The bridge reserves a row in a
write transaction before calling Slack; only an explicit acceptance with a
valid message identifier marks it sent. Anything uncertain is recorded as
unconfirmed and never resent automatically.
"""

import hashlib
import sqlite3
import time

BINDING_COLUMNS = ("app_id", "team_id", "user_id", "bot_id")


def _table_exists(db, name: str) -> bool:
    try:
        return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                          (name,)).fetchone() is not None
    except sqlite3.Error:
        return False


def result_digest(result) -> str:
    raw = (result or "").encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def create_delivery(db, *, task_id, event_id, binding, channel, thread_ts, category,
                    version=1, payload=None, display_kind=None, body_version=None,
                    reason=None, now=None) -> int | None:
    """Insert one outbox row; identical keys are idempotent."""
    if not _table_exists(db, "deliveries"):
        return None
    now = time.time() if now is None else now
    app_id, team_id, user_id, bot_id = binding
    cur = db.execute("""INSERT OR IGNORE INTO deliveries
        (task_id,event_id,app_id,team_id,user_id,bot_id,channel,thread_ts,category,
         version,state,not_before,reason,display_kind,body_version,payload,created,updated)
        VALUES (?,?,?,?,?,?,?,?,?,?,'pending',0,?,?,?,?,?,?)""", (
        task_id, event_id, app_id, team_id, user_id, bot_id, channel, thread_ts,
        category, version, reason, display_kind, body_version, payload, now, now))
    if not cur.rowcount:
        row = db.execute("""SELECT id FROM deliveries WHERE app_id=? AND team_id=?
            AND user_id=? AND bot_id=? AND COALESCE(event_id,'')=? AND COALESCE(task_id,0)=?
            AND category=? AND version=?""", (
            app_id, team_id, user_id, bot_id, event_id or "", task_id or 0,
            category, version)).fetchone()
        return row[0] if row else None
    return cur.lastrowid


def rows_for_task(db, task_id: int, category: str | None = None) -> list[dict]:
    if not _table_exists(db, "deliveries"):
        return []
    sql = "SELECT * FROM deliveries WHERE task_id=?"
    params = [task_id]
    if category:
        sql += " AND category=?"
        params.append(category)
    sql += " ORDER BY version, id"
    return [dict(row) for row in db.execute(sql, params)]


def receipt_row(db, task_id: int) -> dict | None:
    rows = rows_for_task(db, task_id, "receipt")
    return rows[-1] if rows else None


def terminal_row(db, task_id: int) -> dict | None:
    rows = rows_for_task(db, task_id, "terminal")
    return rows[-1] if rows else None


def channel_until(db, channel: str, now: float) -> float:
    if not _table_exists(db, "delivery_channels"):
        return 0.0
    row = db.execute("SELECT until FROM delivery_channels WHERE channel=?", (channel,)).fetchone()
    if row is None:
        return 0.0
    return row[0] if row[0] > now else 0.0


def set_channel_backoff(db, channel: str, until: float, reason: str, now: float) -> None:
    if not _table_exists(db, "delivery_channels"):
        return
    db.execute("""INSERT INTO delivery_channels(channel,until,reason,updated)
        VALUES (?,?,?,?) ON CONFLICT(channel) DO UPDATE SET
        until=excluded.until,reason=excluded.reason,updated=excluded.updated""",
               (channel, until, reason, now))


def clear_channel_backoff(db, channel: str) -> None:
    if not _table_exists(db, "delivery_channels"):
        return
    db.execute("DELETE FROM delivery_channels WHERE channel=?", (channel,))


def alert(db, task_id, delivery_id, reason: str, now: float | None = None) -> None:
    if not _table_exists(db, "delivery_alerts"):
        return
    now = time.time() if now is None else now
    db.execute("""INSERT INTO delivery_alerts(task_id,delivery_id,reason,created)
        VALUES (?,?,?,?)""", (task_id, delivery_id, reason, now))


def claim(db, delivery_id: int, now: float) -> bool:
    cur = db.execute("""UPDATE deliveries SET state='sending',updated=?
        WHERE id=? AND state='pending' AND not_before<=?""", (now, delivery_id, now))
    return bool(cur.rowcount)


def mark_sent(db, delivery_id: int, remote_ts, now: float, *,
              display_kind: str | None = None, body_version: str | None = None) -> None:
    db.execute("""UPDATE deliveries SET state='sent',remote_ts=?,updated=?,
        display_kind=COALESCE(?,display_kind),body_version=COALESCE(?,body_version)
        WHERE id=?""", (remote_ts, now, display_kind, body_version, delivery_id))


def mark_failed(db, delivery_id: int, reason: str, now: float) -> None:
    db.execute("""UPDATE deliveries SET state='failed',reason=?,updated=?
        WHERE id=?""", (reason, now, delivery_id))


def mark_unconfirmed(db, delivery_id: int, reason: str, now: float) -> None:
    db.execute("""UPDATE deliveries SET state='unconfirmed',reason=?,updated=?
        WHERE id=?""", (reason, now, delivery_id))


def reschedule(db, delivery_id: int, not_before: float, reason: str, now: float) -> None:
    db.execute("""UPDATE deliveries SET state='pending',not_before=?,reason=?,updated=?
        WHERE id=?""", (not_before, reason, now, delivery_id))


def cancel(db, delivery_id: int, reason: str, now: float) -> None:
    db.execute("""UPDATE deliveries SET state='cancelled',reason=?,updated=?
        WHERE id=? AND state IN ('pending','sending')""", (reason, now, delivery_id))
