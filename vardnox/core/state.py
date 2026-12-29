"""SQLite task history. A single worker owns all running tasks."""

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .errors import HINTS
from .policy import Policy
from .schedule import advance_due, initial_due


class State:
    def __init__(self, home: Path, *, migrate: bool = True):
        self.db = sqlite3.connect(home / "tasks/state.sqlite3", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.policy = Policy(self.db)
        self.approval_timeout = 600
        # Read-only entry points open an existing home without upgrading it;
        # they must never rewrite a migrated database just to show status.
        if migrate and self.db.execute("PRAGMA user_version").fetchone()[0] < 3:
            # Two CLI processes may open an old home at the same time.
            with self.write_transaction():
                if self.db.execute("PRAGMA user_version").fetchone()[0] == 0:
                    self._initialize_schema()
                if self.db.execute("PRAGMA user_version").fetchone()[0] == 1:
                    self.policy.migrate()
                if self.db.execute("PRAGMA user_version").fetchone()[0] < 3:
                    self._migrate_v3()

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

    def _migrate_v3(self) -> None:
        """Multi-attempt ledger, cooldowns, approvals and conversation branches."""
        db = self.db
        attempt_columns = {row["name"] for row in db.execute("PRAGMA table_info(call_attempts)")}
        if attempt_columns and "id" not in attempt_columns:
            # Preserve every old charge row while allowing several attempts per task.
            db.execute("ALTER TABLE call_attempts RENAME TO call_attempts_v2")
            db.execute("""CREATE TABLE call_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL, day TEXT NOT NULL,
                charged_at REAL NOT NULL, attempt_no INTEGER NOT NULL DEFAULT 1,
                alias TEXT, model TEXT, outcome TEXT, error_code TEXT, finished_at REAL
            )""")
            db.execute("""INSERT INTO call_attempts(task_id,day,charged_at,attempt_no,alias,model,outcome)
                SELECT task_id,day,charged_at,1,NULL,NULL,'legacy' FROM call_attempts_v2 ORDER BY task_id""")
            db.execute("DROP TABLE call_attempts_v2")
        elif not attempt_columns:
            db.execute("""CREATE TABLE call_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL, day TEXT NOT NULL,
                charged_at REAL NOT NULL, attempt_no INTEGER NOT NULL DEFAULT 1,
                alias TEXT, model TEXT, outcome TEXT, error_code TEXT, finished_at REAL
            )""")
        db.execute("""CREATE INDEX IF NOT EXISTS attempts_task ON call_attempts(task_id, id)""")
        task_columns = {row["name"] for row in db.execute("PRAGMA table_info(tasks)")}
        for name, declaration in (("conv_key", "TEXT"), ("data_class", "TEXT DEFAULT 'personal'")):
            if name not in task_columns:
                db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {declaration}")
        db.execute("""CREATE TABLE IF NOT EXISTS model_cooldowns (
            pool_key TEXT PRIMARY KEY, until REAL, reason TEXT NOT NULL, updated REAL NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS approvals (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL,
            channel TEXT NOT NULL, thread_ts TEXT, user_id TEXT NOT NULL,
            app_id TEXT, team_id TEXT, bot_id TEXT,
            candidate_alias TEXT NOT NULL, candidate_model TEXT NOT NULL DEFAULT '',
            candidate_fingerprint TEXT NOT NULL,
            reason TEXT NOT NULL, context_scope TEXT NOT NULL, fee_info TEXT NOT NULL,
            created_at REAL NOT NULL, expires_at REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', decided_at REAL, consumed_at REAL,
            notified_at REAL, message_channel TEXT, message_ts TEXT
        )""")
        db.execute("""CREATE INDEX IF NOT EXISTS approvals_task ON approvals(task_id, id)""")
        db.execute("""CREATE TABLE IF NOT EXISTS conversation_branches (
            conv_key TEXT PRIMARY KEY, branch_id TEXT NOT NULL, updated REAL NOT NULL,
            fresh INTEGER NOT NULL DEFAULT 0
        )""")
        db.execute("PRAGMA user_version=3")

    def enqueue(self, task: str, due: float) -> int:
        if not task.strip():
            raise ValueError("Empty task")
        cur = self.db.execute("INSERT INTO tasks(task, due) VALUES (?, ?)", (task, due))
        return cur.lastrowid

    def cancel(self, task_id: int) -> None:
        with self.write_transaction():
            cur = self.db.execute("""
                UPDATE tasks SET status='cancelled', finished=?
                WHERE id=? AND status IN ('queued','awaiting_approval')
            """, (time.time(), task_id))
            if not cur.rowcount:
                raise ValueError("Task missing or no longer queued")
            self.db.execute("""UPDATE approvals SET status='cancelled', decided_at=?
                WHERE task_id=? AND status IN ('pending','approved')""", (time.time(), task_id))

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
                "SELECT kind, spec FROM schedules WHERE id=? AND (enabled=0 OR auto_pause_reason IS NOT NULL)", (schedule_id,)).fetchone()
            if row is None:
                raise ValueError("Schedule missing or already enabled")
            next_due = initial_due(row["kind"], row["spec"], now)
            self.db.execute("""UPDATE schedules SET enabled=1,next_due=?,last_error=NULL,
                failure_count=0,last_failure_task_id=NULL,auto_pause_reason=NULL,auto_pause_task_id=NULL
                WHERE id=?""", (next_due, schedule_id))
            self.policy.event(now, "schedule_resumed", "manual_resume", schedule_id=schedule_id)

    def remove_schedule(self, schedule_id: int) -> None:
        with self.write_transaction():
            if self.db.execute("""SELECT 1 FROM schedules s WHERE id=? AND auto_pause_reason IS NOT NULL
                AND EXISTS(SELECT 1 FROM tasks WHERE schedule_id=s.id AND status='queued')""",
                               (schedule_id,)).fetchone():
                raise ValueError("Automatically paused schedule has queued tasks; cancel them or resume first")
            cur = self.db.execute("DELETE FROM schedules WHERE id=?", (schedule_id,))
            if not cur.rowcount:
                raise ValueError("Unknown schedule")

    def materialize(self, now: float) -> list[int]:
        """Keep at most one queued task per rule, advancing even when coalesced."""
        created = []
        with self.write_transaction():
            if self.policy.reasons(now):
                return []
            rows = self.db.execute("""
                SELECT id, task, kind, spec, next_due FROM schedules
                WHERE enabled=1 AND auto_pause_reason IS NULL AND next_due<=? ORDER BY next_due, id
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
        if self.policy.reasons(now):
            return None
        return self.db.execute("""
            UPDATE tasks SET status='running', started=?
            WHERE id=(SELECT t.id FROM tasks t LEFT JOIN schedules s ON t.schedule_id=s.id
                      WHERE t.status='queued' AND t.due<=? AND s.auto_pause_reason IS NULL
                        AND (t.conv_key IS NULL OR NOT EXISTS (
                            SELECT 1 FROM tasks p WHERE p.conv_key=t.conv_key
                              AND p.status='awaiting_approval' AND p.id<t.id))
                      ORDER BY t.due,t.id LIMIT 1)
            RETURNING id, task, conv_key, data_class
        """, (now, now)).fetchone()

    def browser_binding(self, task_id: int, config: dict):
        """Return (url, origin) only for a still-authorised Slack DM browser task.

        Requires the task to be a private-message task bound to the configured
        app, workspace and owner, with an approved origin. Anything else -
        revoked origin, changed binding, disabled browser - returns None.
        """
        from .browser import PageUrlError, load_browser_config, normalize_origin, normalize_page_url
        from ..slack import load_slack_config

        try:
            browser = load_browser_config(config)
            slack = load_slack_config(config)
        except ValueError:
            return None
        if not browser.enabled or browser.mode != "slack_dm" or slack is None:
            return None
        try:
            row = self.db.execute("""
                SELECT b.browser_url, m.channel, m.app_id, m.team_id, m.user_id, m.bot_id
                FROM browser_tasks b JOIN slack_messages m ON m.task_id=b.task_id
                WHERE b.task_id=?""", (task_id,)).fetchone()
        except sqlite3.OperationalError:
            return None
        if row is None or not row["browser_url"] or not row["channel"].startswith("D"):
            return None
        if (row["app_id"], row["team_id"], row["user_id"]) != (slack.app_id, slack.team_id, slack.user_id):
            return None
        # A nil bot_id row is not a normal binding; ignore it explicitly.
        if not row["bot_id"]:
            return None
        try:
            url, origin = normalize_page_url(row["browser_url"])
            if normalize_origin(origin) not in browser.allowed_origins:
                return None
        except PageUrlError:
            return None
        return url, origin

    def is_browser_task(self, task_id: int) -> bool:
        try:
            return self.db.execute(
                """SELECT 1 FROM browser_tasks WHERE task_id=?
                   AND (browser_url IS NOT NULL OR web_mode IS NOT NULL)""",
                (task_id,)).fetchone() is not None
        except sqlite3.OperationalError:
            return False

    def web_binding(self, task_id: int, config: dict):
        """Return the public-web task binding when still authorised, else None."""
        from .browser import load_browser_config
        from ..slack import load_slack_config

        try:
            browser = load_browser_config(config)
            slack = load_slack_config(config)
        except ValueError:
            return None
        if not browser.enabled or browser.mode != "public_web" or slack is None:
            return None
        try:
            row = self.db.execute("""
                SELECT b.browser_url, b.web_query, m.channel, m.app_id, m.team_id, m.user_id, m.bot_id
                FROM browser_tasks b JOIN slack_messages m ON m.task_id=b.task_id
                WHERE b.task_id=? AND b.web_mode='public_web'""", (task_id,)).fetchone()
        except sqlite3.OperationalError:
            return None
        if row is None or not row["channel"].startswith("D") or not row["bot_id"]:
            return None
        if (row["app_id"], row["team_id"], row["user_id"]) != (slack.app_id, slack.team_id, slack.user_id):
            return None
        return {"mode": "public_web", "query": row["web_query"] or "",
                "seed_url": row["browser_url"]}

    def save_browser_progress(self, task_id: int, progress) -> None:
        try:
            import json
            self.db.execute("UPDATE browser_tasks SET progress=? WHERE task_id=?",
                            (json.dumps(progress, ensure_ascii=False) if progress else None, task_id))
        except sqlite3.OperationalError:
            pass

    def load_browser_progress(self, task_id: int):
        import json
        try:
            row = self.db.execute("SELECT progress FROM browser_tasks WHERE task_id=?",
                                  (task_id,)).fetchone()
        except sqlite3.OperationalError:
            return None
        if row is None or not row["progress"]:
            return None
        try:
            return json.loads(row["progress"])
        except ValueError:
            return None

    def finish(self, task_id: int, status: str, *, result=None, error=None, error_code=None,
               browser_outcome=None, browser_reason=None, browser_record=None) -> None:
        with self.write_transaction():
            now = time.time()
            row = self.db.execute("""UPDATE tasks SET status=?,finished=?,result=?,error=?,error_code=?
                WHERE id=? AND status IN ('running','awaiting_approval') RETURNING schedule_id""",
                                  (status, now, result, error, error_code, task_id)).fetchone()
            if row is not None:
                if browser_outcome is not None:
                    record = browser_record or {}
                    sources = record.get("sources")
                    first = sources[0] if isinstance(sources, list) and sources else {}
                    self.db.execute("""UPDATE browser_tasks SET browser_outcome=?, browser_reason=?,
                        final_url=?, title=?, read_at=?, truncated=?, http_status=?, sources=?
                        WHERE task_id=?""", (
                        browser_outcome, browser_reason,
                        record.get("url") or first.get("url"),
                        record.get("title") or first.get("title"),
                        record.get("read_at") or first.get("read_at"),
                        1 if record.get("truncated") else 0,
                        record.get("http_status"), json.dumps(sources, ensure_ascii=False)
                        if isinstance(sources, list) and sources else None, task_id))
                # A page that could not be read is not a model failure: keep the
                # attempt charged, never reset or increment the failure counter.
                if browser_outcome != "unavailable":
                    self.policy.finished(task_id, row[0], status, error_code, now)

    def reserve_attempt(self, task_id, settings):
        with self.write_transaction():
            now = time.time()
            self.policy.configure(settings, now)
            return self.policy.reserve(task_id, now)

    def reserve_candidate_attempt(self, task_id, settings, alias, model):
        with self.write_transaction():
            now = time.time()
            self.policy.configure(settings, now)
            return self.policy.reserve_for_candidate(task_id, now, alias, model)

    def attempt_records(self, task_id: int) -> list[dict]:
        try:
            return [dict(row) for row in self.db.execute(
                "SELECT * FROM call_attempts WHERE task_id=? ORDER BY id", (task_id,))]
        except sqlite3.OperationalError:
            return []  # Pre-v3 home opened read-only: no multi-attempt ledger yet.

    def pause_for_approval(self, task_id: int, *, candidate, reason: str, context_scope: str,
                           now: float) -> int:
        """Move a running task to awaiting_approval and record one pending request."""
        with self.write_transaction():
            try:
                row = self.db.execute("""SELECT m.channel,m.thread_ts,m.user_id,m.app_id,m.team_id,m.bot_id
                    FROM slack_messages m WHERE m.task_id=?""", (task_id,)).fetchone()
            except sqlite3.OperationalError:
                row = None
            if row is not None:
                channel, thread_ts, user_id = row["channel"], row["thread_ts"], row["user_id"]
                app_id, team_id, bot_id = row["app_id"], row["team_id"], row["bot_id"]
            else:
                channel, thread_ts, user_id = "local", None, "local"
                app_id = team_id = bot_id = None
            cur = self.db.execute("""INSERT INTO approvals
                (task_id,channel,thread_ts,user_id,app_id,team_id,bot_id,candidate_alias,
                 candidate_model,candidate_fingerprint,reason,context_scope,fee_info,created_at,expires_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                    task_id, channel, thread_ts, user_id, app_id, team_id, bot_id,
                    candidate.alias, candidate.model, candidate.fingerprint(), reason, context_scope,
                    candidate.fee_info or "费用未知", now, now + self.approval_timeout))
            self.db.execute("""UPDATE tasks SET status='awaiting_approval', started=NULL
                WHERE id=? AND status='running'""", (task_id,))
            return cur.lastrowid

    def approval_for_task(self, task_id: int, statuses=("pending", "approved")):
        marks = ",".join("?" for _ in statuses)
        return self.db.execute(f"""SELECT * FROM approvals WHERE task_id=? AND status IN ({marks})
            ORDER BY id DESC LIMIT 1""", (task_id, *statuses)).fetchone()

    def decide_approval(self, approval_id: int, decision: str, now: float) -> bool:
        if decision not in ("approved", "denied"):
            raise ValueError("Unknown approval decision")
        with self.write_transaction():
            cur = self.db.execute("""UPDATE approvals SET status=?, decided_at=?
                WHERE id=? AND status='pending'""", (decision, now, approval_id))
            if cur.rowcount and decision == "denied":
                self.db.execute("""UPDATE tasks SET status='cancelled', finished=?,
                    error='Paid fallback denied.', error_code='approval_denied'
                    WHERE id=(SELECT task_id FROM approvals WHERE id=?) AND status='awaiting_approval'""",
                    (now, approval_id))
            elif cur.rowcount and decision == "approved":
                # Requeue the paused task so the worker can atomically consume
                # the approval and charge the paid attempt in one transaction.
                # Keep its original due so it runs ahead of later messages of
                # the same conversation that queued up while it was waiting.
                self.db.execute("""UPDATE tasks SET status='queued', started=NULL
                    WHERE id=(SELECT task_id FROM approvals WHERE id=?)
                      AND status='awaiting_approval'""", (approval_id,))
            return bool(cur.rowcount)

    def expire_approvals(self, now: float) -> int:
        """Expire pending approvals whose window closed without any reply."""
        expired = 0
        with self.write_transaction():
            rows = self.db.execute("""SELECT id,task_id FROM approvals
                WHERE status='pending' AND expires_at<=?""", (now,)).fetchall()
            for row in rows:
                cur = self.db.execute("""UPDATE approvals SET status='expired', decided_at=?
                    WHERE id=? AND status='pending'""", (now, row["id"]))
                if cur.rowcount:
                    expired += 1
                    self.finish(row["task_id"], "cancelled", error="Paid approval expired.",
                                error_code="approval_expired")
        return expired

    def consume_approval(self, approval_id: int, now: float) -> bool:
        cur = self.db.execute("""UPDATE approvals SET status='consumed', consumed_at=?
            WHERE id=? AND status='approved'""", (now, approval_id))
        return bool(cur.rowcount)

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
                WHERE status IN ('queued', 'running', 'awaiting_approval')
                   OR id IN (SELECT id FROM tasks ORDER BY id DESC LIMIT 30)
                ORDER BY id DESC
            """)
            return [dict(row) for row in rows]
        row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise ValueError("Unknown task")
        error_code = row["error_code"] if "error_code" in row.keys() else None
        result = {**row, "hint": HINTS.get(error_code),
                  "attempts": self.attempt_records(task_id)}
        # A legacy home opened read-only may predate columns added by upgrades.
        for name, default in (("error_code", None), ("schedule_id", None),
                              ("conv_key", None), ("data_class", None)):
            result.setdefault(name, default)
        try:
            approval = self.db.execute("""SELECT id,task_id,candidate_alias,candidate_model,reason,
                context_scope,fee_info,created_at,expires_at,status,decided_at,consumed_at
                FROM approvals WHERE task_id=? ORDER BY id DESC LIMIT 1""", (task_id,)).fetchone()
        except sqlite3.OperationalError:
            approval = None
        result["approval"] = dict(approval) if approval else None
        try:
            browser = self.db.execute("""SELECT browser_outcome,browser_reason,final_url,title,read_at,
                truncated,http_status,web_mode,web_query,sources FROM browser_tasks WHERE task_id=?""",
                (task_id,)).fetchone()
        except sqlite3.OperationalError:
            browser = None
        result["browser"] = dict(browser) if browser else None
        return result
