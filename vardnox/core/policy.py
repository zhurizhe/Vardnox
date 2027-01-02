"""Durable failure gates and conservative per-home UTC call-attempt accounting."""

import re
from dataclasses import dataclass
from datetime import datetime, timezone

from .errors import HINTS


@dataclass(frozen=True)
class PolicyConfig:
    failure_threshold: int = 3
    daily_call_limit: int = 10


def load_policy(config: dict) -> PolicyConfig:
    spec = config.get("policy", {})
    if not isinstance(spec, dict) or spec.keys() - {"failure_threshold", "daily_call_limit"}:
        raise ValueError("Expected [policy] with failure_threshold and daily_call_limit")
    values = {}
    for key, default in (("failure_threshold", 3), ("daily_call_limit", 10)):
        value = spec.get(key, default)
        if type(value) is not int or not 1 <= value <= 9223372036854775807:
            raise ValueError(f"policy.{key} must be a positive SQLite integer")
        values[key] = value
    return PolicyConfig(**values)


def utc_day(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).date().isoformat()


_HINTS = {
    "consecutive_failures": "Review queued tasks and fix the cause; use policy resume or schedule resume.",
    "clock_rollback": "Correct UTC time, review the ledger, then use policy resume.",
    "daily_budget": "Wait for the next UTC day or explicitly raise daily_call_limit.",
    "failure": "Review the safe task diagnosis before submitting a new task.",
    "manual_resume": "Only unstarted queued tasks can continue; charged attempts are not refunded.",
    "config_changed": "Review the configured positive failure threshold and daily call limit.",
}


class Policy:
    """All mutations run inside State.write_transaction, never committing here."""

    ROLE_PREFIX = {None: "", "research": "", "chat": "chat_", "development": "dev_"}

    def __init__(self, db, role=None):
        self.db = db
        self.role = role
        if role not in self.ROLE_PREFIX:
            raise ValueError("Invalid worker role")

    def execute(self, sql, args=()):
        prefix = self.ROLE_PREFIX[self.role]
        if prefix:
            sql = re.sub(r"\b(policy_state|policy_days|policy_events|model_cooldowns)\b",
                         prefix + r"\1", sql)
        return self.db.execute(sql, args)

    def used(self, day):
        row = self.execute("SELECT used FROM policy_days WHERE day=?", (day,)).fetchone()
        return row[0] if row else 0

    def cursor(self):
        return self.execute("SELECT coalesce(max(id),0) FROM policy_events").fetchone()[0]

    def charge_day(self, day):
        self.execute("INSERT OR IGNORE INTO policy_days(day) VALUES (?)", (day,))
        self.execute("UPDATE policy_days SET used=used+1 WHERE day=?", (day,))
        self.execute("UPDATE policy_state SET last_day=? WHERE id=1", (day,))

    def role_clause(self, alias=""):
        return (f" AND {alias}queue_role=?", (self.role,)) if self.role else ("", ())

    def migrate(self):
        for name, declaration in (
            ("failure_count", "INTEGER NOT NULL DEFAULT 0"),
            ("last_failure_task_id", "INTEGER"),
            ("auto_pause_reason", "TEXT"),
            ("auto_pause_task_id", "INTEGER"),
        ):
            self.execute(f"ALTER TABLE schedules ADD COLUMN {name} {declaration}")
        self.execute("""CREATE TABLE policy_state (
            id INTEGER PRIMARY KEY CHECK(id=1), failure_count INTEGER NOT NULL DEFAULT 0,
            last_failure_task_id INTEGER, pause_reason TEXT, pause_task_id INTEGER,
            clock_paused INTEGER NOT NULL DEFAULT 0, last_day TEXT,
            failure_threshold INTEGER NOT NULL DEFAULT 3, daily_call_limit INTEGER NOT NULL DEFAULT 10
        )""")
        self.execute("INSERT INTO policy_state(id) VALUES(1)")
        self.execute("""CREATE TABLE policy_days (
            day TEXT PRIMARY KEY, used INTEGER NOT NULL DEFAULT 0,
            exhaustion_recorded INTEGER NOT NULL DEFAULT 0
        )""")
        self.execute("""CREATE TABLE call_attempts (
            task_id INTEGER PRIMARY KEY, day TEXT NOT NULL, charged_at REAL NOT NULL
        )""")
        self.execute("""CREATE TABLE policy_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, utc_time TEXT NOT NULL, type TEXT NOT NULL,
            task_id INTEGER, schedule_id INTEGER, error_code TEXT, count INTEGER,
            limit_value INTEGER, reason TEXT NOT NULL, hint TEXT NOT NULL
        )""")
        self.execute("PRAGMA user_version=2")

    def row(self):
        return self.execute("SELECT * FROM policy_state WHERE id=1").fetchone()

    def event(self, now, kind, reason, *, task_id=None, schedule_id=None,
              error_code=None, count=None, limit_value=None):
        self.execute("""INSERT INTO policy_events
            (utc_time,type,task_id,schedule_id,error_code,count,limit_value,reason,hint)
            VALUES(?,?,?,?,?,?,?,?,?)""", (
                datetime.fromtimestamp(now, timezone.utc).isoformat(), kind,
                task_id, schedule_id, error_code, count, limit_value, reason, _HINTS[reason]))

    def configure(self, settings: PolicyConfig, now):
        previous = self.row()
        for key in ("failure_threshold", "daily_call_limit"):
            value = getattr(settings, key)
            if previous[key] != value:
                self.execute(f"UPDATE policy_state SET {key}=? WHERE id=1", (value,))
                self.event(now, key + "_changed", "config_changed", count=previous[key], limit_value=value)
            # Dot v9 shares threshold/limit settings across per-role gates.
            if (self.role in ("chat", "research")
                    and self.db.execute("PRAGMA user_version").fetchone()[0] >= 9):
                self.db.execute(f"UPDATE policy_state SET {key}=? WHERE id=1", (value,))
        self.enforce(now)

    def enforce(self, now):
        row = self.row()
        threshold = row["failure_threshold"]
        if row["failure_count"] >= threshold and row["pause_reason"] is None:
            self.execute("""UPDATE policy_state SET pause_reason='consecutive_failures',
                pause_task_id=last_failure_task_id WHERE id=1""")
            self.event(now, "instance_paused", "consecutive_failures",
                       task_id=row["last_failure_task_id"], count=row["failure_count"], limit_value=threshold)
        role_clause, role_args = self.role_clause()
        # Dot keeps legacy schedules as immutable history. Only mapped Dot
        # schedules participate in its failure gate; v7 behavior is unchanged.
        mapped = (" AND id IN (SELECT schedule_id FROM dot_schedule_meta)"
                  if self.db.execute("PRAGMA user_version").fetchone()[0] >= 8 else "")
        rules = self.execute("""SELECT id,failure_count,last_failure_task_id FROM schedules
            WHERE failure_count>=? AND auto_pause_reason IS NULL""" + role_clause + mapped,
            (threshold, *role_args)).fetchall()
        for rule in rules:
            self.execute("""UPDATE schedules SET enabled=0,auto_pause_reason='consecutive_failures',
                auto_pause_task_id=last_failure_task_id WHERE id=?""", (rule["id"],))
            if mapped:
                self.execute("""UPDATE dot_schedule_meta SET status='paused',version=version+1
                    WHERE schedule_id=? AND status='active'""", (rule["id"],))
            self.event(now, "schedule_paused", "consecutive_failures", schedule_id=rule["id"],
                       task_id=rule["last_failure_task_id"], count=rule["failure_count"], limit_value=threshold)
        day = utc_day(now)
        if row["last_day"] is not None and day < row["last_day"]:
            if not row["clock_paused"]:
                self.execute("UPDATE policy_state SET clock_paused=1 WHERE id=1")
                self.event(now, "clock_paused", "clock_rollback")
            return
        if not self.execute("SELECT 1 FROM policy_days WHERE day=?", (day,)).fetchone():
            self.execute("INSERT INTO policy_days(day) VALUES(?)", (day,))
        bucket = self.execute("SELECT * FROM policy_days WHERE day=?", (day,)).fetchone()
        if bucket["used"] >= row["daily_call_limit"] and not bucket["exhaustion_recorded"]:
            self.execute("UPDATE policy_days SET exhaustion_recorded=1 WHERE day=?", (day,))
            self.event(now, "budget_exhausted", "daily_budget", count=bucket["used"],
                       limit_value=row["daily_call_limit"])

    def reasons(self, now):
        row = self.row()
        reasons = []
        if row["pause_reason"]:
            reasons.append(row["pause_reason"])
        if row["clock_paused"] or row["last_day"] and utc_day(now) < row["last_day"]:
            reasons.append("clock_rollback")
        day = utc_day(now)
        used = self.execute("SELECT used FROM policy_days WHERE day=?", (day,)).fetchone()
        used = used[0] if used else 0
        limit = row["daily_call_limit"]
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if self.role in ("chat", "research", "development") and version >= 9:
            # Shared hard daily cap across role ledgers (v9 chat+research, v11 adds development).
            roles = [name for name in ("research", "chat", "development")
                     if name != self.role and (version >= 11 or name != "development")]
            used += sum(Policy(self.db, name).used(day) for name in roles)
            limit = Policy(self.db).row()["daily_call_limit"]
        elif self.role is None and version >= 9:
            used += Policy(self.db, "chat").used(day)
            if version >= 11:
                used += Policy(self.db, "development").used(day)
        if used >= limit:
            reasons.append("daily_budget")
        return reasons

    def finished(self, task_id, schedule_id, status, error_code, now):
        if status == "succeeded":
            self.execute("UPDATE policy_state SET failure_count=0,last_failure_task_id=NULL WHERE id=1")
            self.execute("UPDATE schedules SET failure_count=0,last_failure_task_id=NULL WHERE id=?",
                            (schedule_id,))
        elif status == "failed":
            self.execute("""UPDATE policy_state SET failure_count=failure_count+1,
                last_failure_task_id=? WHERE id=1""", (task_id,))
            self.execute("""UPDATE schedules SET failure_count=failure_count+1,
                last_failure_task_id=? WHERE id=?""", (task_id, schedule_id))
            self.event(now, "task_failed", "failure", task_id=task_id, schedule_id=schedule_id,
                       error_code=error_code if error_code in HINTS else "unknown",
                       count=self.row()["failure_count"], limit_value=self.row()["failure_threshold"])
            self.enforce(now)

    def reserve(self, task_id, now):
        """Legacy single-attempt reservation: one charge per task, as before."""
        return self.reserve_for_candidate(task_id, now, None, None) is not False

    def reserve_for_candidate(self, task_id, now, alias=None, model=None):
        """Charge one attempt for this task and candidate.

        With alias=None the historical single-attempt rule applies (a task can
        be charged once). With an alias each candidate may be attempted at
        most once per task, while the task can accumulate several attempts.
        Returns the new attempt row id, or False when the task must be requeued.
        """
        self.enforce(now)
        role_clause, role_args = self.role_clause()
        job = self.execute("SELECT status,schedule_id FROM tasks WHERE id=?" + role_clause, (task_id, *role_args)).fetchone()
        if job is None or job["status"] != "running":
            raise RuntimeError("Task is no longer running; invocation refused")
        if alias is None:
            if self.execute("SELECT 1 FROM call_attempts WHERE task_id=?", (task_id,)).fetchone():
                raise RuntimeError("Task already has a charged attempt; invocation refused")
        else:
            if self.execute("""SELECT 1 FROM call_attempts WHERE task_id=? AND alias=?""",
                               (task_id, alias)).fetchone():
                raise RuntimeError("Candidate already has a charged attempt for this task; invocation refused")
        rule = self.execute("SELECT auto_pause_reason FROM schedules WHERE id=?",
                               (job["schedule_id"],)).fetchone()
        if self.reasons(now) or rule and rule[0]:
            self.execute("UPDATE tasks SET status='queued',started=NULL WHERE id=?", (task_id,))
            return False
        day = utc_day(now)
        number = self.execute("SELECT count(*) FROM call_attempts WHERE task_id=?",
                                 (task_id,)).fetchone()[0] + 1
        cur = self.execute("""INSERT INTO call_attempts
            (task_id,day,charged_at,attempt_no,alias,model,outcome)
            VALUES(?,?,?,?,?,?,'started')""", (task_id, day, now, number, alias, model))
        self.charge_day(day)
        self.enforce(now)
        return cur.lastrowid

    def finish_attempt(self, attempt_id, outcome, error_code=None, now=None):
        now = time.time() if now is None else now
        self.execute("""UPDATE call_attempts SET outcome=?,error_code=?,finished_at=?
            WHERE id=?""", (outcome, error_code, now, attempt_id))

    def set_cooldown(self, pool_key, until, reason, now):
        self.execute("""INSERT INTO model_cooldowns(pool_key,until,reason,updated)
            VALUES(?,?,?,?) ON CONFLICT(pool_key) DO UPDATE SET
            until=excluded.until,reason=excluded.reason,updated=excluded.updated""",
                        (pool_key, until, reason, now))

    def clear_cooldown(self, pool_key):
        self.execute("DELETE FROM model_cooldowns WHERE pool_key=?", (pool_key,))

    def cooldowns(self, now=None):
        rows = self.execute("SELECT * FROM model_cooldowns").fetchall()
        result = {}
        for row in rows:
            # until is NULL for quota exhaustion that needs manual recovery.
            if row["until"] is None or row["until"] > (time.time() if now is None else now):
                result[row["pool_key"]] = float("inf") if row["until"] is None else row["until"]
        return result

    def resume(self, now):
        row = self.row()
        if row["last_day"] and utc_day(now) < row["last_day"]:
            raise ValueError("UTC time is earlier than the last charged day; correct the clock first")
        self.execute("""UPDATE policy_state SET failure_count=0,last_failure_task_id=NULL,
            pause_reason=NULL,pause_task_id=NULL,clock_paused=0 WHERE id=1""")
        self.event(now, "instance_resumed", "manual_resume")

    def events(self, after=0, limit=100):
        return [dict(row) for row in self.execute(
            "SELECT * FROM policy_events WHERE id>? ORDER BY id LIMIT ?", (after, limit))]

    def snapshot(self, now):
        row = dict(self.row())
        role_clause, role_args = self.role_clause()
        task_clause, task_args = self.role_clause("t.")
        day = utc_day(now)
        used = self.execute("SELECT used FROM policy_days WHERE day=?", (day,)).fetchone()
        reasons = self.reasons(now)
        return {
            "utc_day": day, "used": used[0] if used else 0, "daily_call_limit": row["daily_call_limit"],
            "last_charged_day": row["last_day"], "failure_count": row["failure_count"],
            "failure_threshold": row["failure_threshold"], "pause_reason": row["pause_reason"],
            "trigger_task_id": row["pause_task_id"], "clock_paused": bool(row["clock_paused"]),
            "blocked_reasons": reasons,
            "blocked_task_ids": [r[0] for r in self.execute("""SELECT t.id FROM tasks t
                LEFT JOIN schedules s ON t.schedule_id=s.id WHERE t.status='queued'
                AND (? OR s.auto_pause_reason IS NOT NULL)""" + task_clause + " ORDER BY t.id", (bool(reasons), *task_args))],
            "schedules": [dict(r) for r in self.execute("""SELECT id,failure_count,auto_pause_reason,
                auto_pause_task_id FROM schedules WHERE 1=1""" + role_clause + " ORDER BY id", role_args)],
        }
