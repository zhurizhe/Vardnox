"""SQLite task history. A single worker owns all running tasks."""

import json
import os
import sqlite3
import time
import tomllib
from contextlib import contextmanager
from pathlib import Path

from .errors import HINTS
from .policy import Policy
from .schedule import advance_due, initial_due

CURRENT_SCHEMA = 11


class State:
    def __init__(self, home: Path, *, migrate: bool = True, dot_migrate: bool = False,
                 restricted: bool = False):
        database = home / "tasks/state.sqlite3"
        self.role = None
        self.restricted = False
        dot = False
        config_path = home / "config.toml"
        if config_path.is_file():
            config = tomllib.loads(config_path.read_text(encoding="utf-8"))
            from ..dot.store import enabled
            dot = enabled(config)
            queue = config.get("task_queue")
            if queue is not None:
                if not isinstance(queue, dict) or set(queue) != {"role", "database"}:
                    raise ValueError("task_queue requires role and database")
                if queue["role"] not in ("research", "chat"):
                    raise ValueError("Invalid task_queue role")
                database = Path(queue["database"])
                if not database.is_absolute() or not database.is_file():
                    raise ValueError("task_queue.database must be an existing absolute SQLite path")
                database = database.resolve()
                self.role = queue["role"]
        self.database = database
        self.db = sqlite3.connect(database, isolation_level=None)
        if migrate:
            # The database belongs to the trusted worker identity only.
            try:
                os.chmod(database.parent, 0o700)
                for path in (database, Path(str(database) + "-wal"), Path(str(database) + "-shm")):
                    if path.exists():
                        os.chmod(path, 0o600)
            except OSError:
                pass
        self.db.row_factory = sqlite3.Row
        self.policy = Policy(self.db, self.role)
        self.approval_timeout = 600
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version > CURRENT_SCHEMA:
            self.db.close()
            raise RuntimeError("Database schema is newer than this program; upgrade Vardnox or restore a backup")
        if version >= 8 and not dot and migrate:
            self.db.close()
            raise RuntimeError("Dot database requires [dot] enabled=true")
        existing = version > 0 or self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1").fetchone() is not None
        if dot and migrate and version < 8 and existing and not dot_migrate:
            self.db.close()
            raise RuntimeError("Dot requires explicit v8 migration; stop writers and back up first")
        # Read-only entry points open an existing home without upgrading it;
        # they must never rewrite a migrated database just to show status.
        if migrate and version < (CURRENT_SCHEMA if dot else 7):
            # Two CLI processes may open an old home at the same time.
            with self.write_transaction():
                version = self.db.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    self._initialize_schema()
                    version = 1
                if version == 1:
                    Policy(self.db).migrate()
                    version = 2
                if version < 3:
                    self._migrate_v3()
                    version = 3
                if version < 4:
                    self._migrate_v4()
                    version = 4
                if version < 5:
                    self._migrate_v5()
                    version = 5
                if version < 6:
                    self._migrate_v6()
                    version = 6
                if version < 7:
                    self._migrate_v7()
                if dot and version < 8:
                    from ..dot.store import migrate as migrate_dot
                    migrate_dot(self.db)
                    version = 8
                if dot and version < 9:
                    from ..dot.store import migrate_v9
                    migrate_v9(self.db)
                    version = 9
                if dot and version < 10:
                    from ..dot.store import migrate_v10
                    migrate_v10(self.db)
                    version = 10
                if dot and version < 11:
                    from ..dot.store import migrate_v11
                    migrate_v11(self.db)
                    version = 11
        if self.db.execute("PRAGMA user_version").fetchone()[0] >= 7:
            if self.role is not None and migrate:
                with self.write_transaction():
                    self.db.execute("UPDATE queue_mode SET split=1 WHERE id=1")
            split = self.db.execute("SELECT split FROM queue_mode WHERE id=1").fetchone()[0]
            if split and self.role is None:
                self.db.close()
                raise ValueError("Shared task database requires an explicit role")
            if self.role is not None and not split:
                self.db.close()
                raise ValueError("Shared task database must first be opened by a worker")
        if self.db.execute("PRAGMA user_version").fetchone()[0] >= 9:
            # Shared budget ledger; failure gates are role-scoped by the caller.
            self.policy = Policy(self.db, self.role)
        if restricted:
            # Research executors get no direct writes; all mutations go through
            # the trusted management layer (management.Management).
            self.restricted = True
            self.db.execute("PRAGMA query_only=1")

    @property
    def worker_role(self):
        return "worker" if self.role is None else "worker-" + self.role

    @property
    def worker_lock(self):
        return self.database.parent / ("worker-" + self.role + ".lock") if self.role else None

    def role_clause(self, alias=""):
        return (f" AND {alias}queue_role=?", (self.role,)) if self.role else ("", ())

    def _migrate_v7(self):
        for table in ("tasks", "schedules"):
            if "queue_role" not in {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN queue_role TEXT NOT NULL DEFAULT 'research' CHECK(queue_role IN ('research','chat'))")
        self.db.execute("CREATE TABLE IF NOT EXISTS queue_mode(id INTEGER PRIMARY KEY CHECK(id=1),split INTEGER NOT NULL DEFAULT 0)")
        self.db.execute("INSERT OR IGNORE INTO queue_mode(id) VALUES(1)")
        self.db.execute("CREATE INDEX IF NOT EXISTS queue_role_due ON tasks(queue_role,status,due,id)")
        self.db.execute("CREATE INDEX IF NOT EXISTS schedule_role_due ON schedules(queue_role,enabled,next_due,id)")
        # Research retains its historical policy and charges. Chat begins a fresh ledger.
        for table in ("policy_state", "policy_days", "policy_events", "model_cooldowns"):
            ddl = self.db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()[0]
            self.db.execute(ddl.replace("CREATE TABLE " + table, "CREATE TABLE IF NOT EXISTS chat_" + table, 1))
        self.db.execute("INSERT OR IGNORE INTO chat_policy_state(id) VALUES(1)")
        self.db.execute("PRAGMA user_version=7")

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

    def _migrate_v4(self) -> None:
        """Service state, durable delivery outbox and read-only query records."""
        db = self.db
        db.execute("""CREATE TABLE IF NOT EXISTS service_status (
            role TEXT PRIMARY KEY, generation TEXT NOT NULL, pid INTEGER,
            started REAL NOT NULL, heartbeat REAL NOT NULL,
            state TEXT NOT NULL DEFAULT 'running',
            current_task INTEGER, task_started REAL, task_deadline REAL,
            progress TEXT, progress_changed REAL,
            connection TEXT, reason TEXT, updated REAL NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS deliveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER, event_id TEXT,
            app_id TEXT NOT NULL, team_id TEXT NOT NULL, user_id TEXT NOT NULL,
            bot_id TEXT NOT NULL, channel TEXT NOT NULL, thread_ts TEXT,
            category TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
            state TEXT NOT NULL DEFAULT 'pending', not_before REAL NOT NULL DEFAULT 0,
            remote_ts TEXT, reason TEXT, display_kind TEXT, body_version TEXT,
            payload TEXT, created REAL NOT NULL, updated REAL NOT NULL
        )""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS delivery_key ON deliveries(
            app_id, team_id, user_id, bot_id, COALESCE(event_id,''),
            COALESCE(task_id,0), category, version)""")
        db.execute("""CREATE INDEX IF NOT EXISTS delivery_pending
            ON deliveries(state, not_before, id)""")
        db.execute("""CREATE TABLE IF NOT EXISTS delivery_channels (
            channel TEXT PRIMARY KEY, until REAL NOT NULL, reason TEXT, updated REAL NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS slack_queries (
            id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE NOT NULL,
            app_id TEXT NOT NULL, team_id TEXT NOT NULL, user_id TEXT NOT NULL,
            bot_id TEXT NOT NULL, channel TEXT NOT NULL, query TEXT NOT NULL,
            task_id INTEGER, response TEXT NOT NULL, created REAL NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS delivery_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER, delivery_id INTEGER,
            reason TEXT NOT NULL, created REAL NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS runtime_notices (
            kind TEXT NOT NULL, generation TEXT NOT NULL, subject TEXT NOT NULL,
            created REAL NOT NULL, PRIMARY KEY(kind, generation, subject)
        )""")
        db.execute("PRAGMA user_version=4")

    def _migrate_v5(self) -> None:
        """Delegation goals, plan versions, runs/steps, saved plans and rules."""
        db = self.db
        task_columns = {row["name"] for row in db.execute("PRAGMA table_info(tasks)")}
        if "run_id" not in task_columns:
            db.execute("ALTER TABLE tasks ADD COLUMN run_id INTEGER")
        db.execute("""CREATE TABLE IF NOT EXISTS goals (
            id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, binding TEXT NOT NULL,
            channel TEXT, thread_ts TEXT, event_id TEXT, request_text TEXT NOT NULL,
            goal_text TEXT NOT NULL, intent TEXT NOT NULL, status TEXT NOT NULL,
            inputs TEXT, constraints TEXT, saved_plan_id INTEGER, rule_id INTEGER,
            created REAL NOT NULL, updated REAL NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT, goal_id INTEGER NOT NULL,
            revision INTEGER NOT NULL, plan TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active', reason TEXT, budget_impact TEXT,
            created REAL NOT NULL, UNIQUE(goal_id, revision)
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER UNIQUE, goal_id INTEGER,
            saved_plan_id INTEGER, rule_id INTEGER, owner TEXT NOT NULL, binding TEXT NOT NULL,
            business_key TEXT UNIQUE NOT NULL, goal_text TEXT NOT NULL,
            plan_revision INTEGER, status TEXT NOT NULL DEFAULT 'queued',
            window_start REAL, window_end REAL, trigger_kind TEXT, trigger_ref TEXT,
            rule_version INTEGER,
            limits TEXT NOT NULL, used TEXT NOT NULL, deadline REAL,
            result TEXT, error_code TEXT, created REAL NOT NULL, updated REAL NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS run_steps (
            id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL,
            step_id TEXT NOT NULL, cap TEXT NOT NULL, input TEXT, depends TEXT,
            status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at REAL, deadline REAL, result TEXT, error_code TEXT,
            effect TEXT, started REAL, finished REAL, UNIQUE(run_id, step_id)
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS run_adjustments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL,
            revision INTEGER NOT NULL, reason TEXT NOT NULL, facts TEXT,
            budget_impact TEXT, created REAL NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS triggers (
            id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT, event_id TEXT,
            goal_id INTEGER, run_id INTEGER, binding TEXT NOT NULL, owner TEXT NOT NULL,
            channel TEXT, thread_ts TEXT, kind TEXT NOT NULL, created REAL NOT NULL,
            UNIQUE(event_id, binding)
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS saved_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, name TEXT,
            goal_text TEXT NOT NULL, plan TEXT NOT NULL, params TEXT,
            version INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL, updated REAL NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS delegation_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, binding TEXT NOT NULL,
            saved_plan_id INTEGER, goal_text TEXT NOT NULL, plan TEXT,
            timezone TEXT NOT NULL, kind TEXT NOT NULL, spec TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1, notify_conditions TEXT, limits TEXT,
            inputs TEXT, version INTEGER NOT NULL DEFAULT 1, next_due REAL, last_window TEXT,
            watermark TEXT, created REAL NOT NULL, updated REAL NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS run_baselines (
            key TEXT PRIMARY KEY, snapshot TEXT, window_start REAL, window_end REAL,
            updated REAL NOT NULL
        )""")
        db.execute("PRAGMA user_version=5")

    def _migrate_v6(self) -> None:
        """Provider quota pools, per-request accounting and delegation approvals."""
        db = self.db
        db.execute("""CREATE TABLE IF NOT EXISTS quota_pools (
            pool_key TEXT PRIMARY KEY,
            window_seconds INTEGER NOT NULL DEFAULT 86400,
            max_requests INTEGER, max_amount INTEGER,
            used_requests INTEGER NOT NULL DEFAULT 0,
            reserved_requests INTEGER NOT NULL DEFAULT 0,
            used_amount INTEGER NOT NULL DEFAULT 0,
            reserved_amount INTEGER NOT NULL DEFAULT 0,
            window_start REAL, reset_at REAL,
            balance_amount INTEGER, balance_unit TEXT, balance_source TEXT,
            sampled_at REAL, balance_expires_at REAL,
            cooldown_until REAL, cooldown_reason TEXT,
            updated REAL NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS transport_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id TEXT UNIQUE NOT NULL,
            task_id INTEGER, run_id INTEGER, step_id TEXT, attempt_id INTEGER,
            candidate_alias TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
            pool_key TEXT NOT NULL DEFAULT '', wire_api TEXT NOT NULL, stream INTEGER NOT NULL DEFAULT 0,
            idempotency_key TEXT NOT NULL,
            phase TEXT NOT NULL, status TEXT, error_code TEXT,
            reserved_amount INTEGER NOT NULL DEFAULT 0,
            settled_amount INTEGER NOT NULL DEFAULT 0,
            currency TEXT, response_id TEXT, provider_receipt TEXT,
            approval_id INTEGER,
            created REAL NOT NULL, updated REAL NOT NULL
        )""")
        db.execute("""CREATE INDEX IF NOT EXISTS transport_task
            ON transport_requests(task_id, id)""")
        db.execute("""CREATE INDEX IF NOT EXISTS transport_run
            ON transport_requests(run_id, step_id)""")
        db.execute("""CREATE TABLE IF NOT EXISTS quota_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, pool_key TEXT, request_id TEXT,
            reason TEXT NOT NULL, created REAL NOT NULL
        )""")
        approval_columns = {row["name"] for row in db.execute("PRAGMA table_info(approvals)")}
        for name, declaration in (
                ("run_id", "INTEGER"), ("step_id", "TEXT"), ("plan_revision", "INTEGER"),
                ("input_digest", "TEXT"), ("amount_cap", "INTEGER"), ("currency", "TEXT")):
            if name not in approval_columns:
                db.execute(f"ALTER TABLE approvals ADD COLUMN {name} {declaration}")
        db.execute("PRAGMA user_version=6")

    def enqueue(self, task: str, due: float) -> int:
        if not task.strip():
            raise ValueError("Empty task")
        cur = self.db.execute("INSERT INTO tasks(task, due, queue_role) VALUES (?, ?, ?)", (task, due, self.role or "research"))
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
            "INSERT INTO schedules(task, kind, spec, next_due, created, queue_role) VALUES (?, ?, ?, ?, ?, ?)",
            (task, kind, spec, next_due, time.time(), self.role or "research"),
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
            role_clause, role_args = self.role_clause()
            rows = self.db.execute("""
                SELECT id, task, kind, spec, next_due, queue_role FROM schedules
                WHERE enabled=1 AND auto_pause_reason IS NULL AND next_due<=?""" + role_clause + " ORDER BY next_due, id", (now, *role_args)).fetchall()
            for row in rows:
                try:
                    next_due = advance_due(row["kind"], row["spec"], row["next_due"], now)
                except (ValueError, OverflowError, OSError) as exc:
                    self.db.execute("UPDATE schedules SET enabled=0, last_error=? WHERE id=?",
                                    (str(exc), row["id"]))
                    continue
                cur = self.db.execute("""
                    INSERT INTO tasks(task, due, schedule_id, queue_role) VALUES (?, ?, ?, ?)
                    ON CONFLICT(schedule_id) WHERE status='queued' AND schedule_id IS NOT NULL
                    DO NOTHING
                """, (row["task"], now, row["id"], row["queue_role"]))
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
        role_clause, role_args = self.role_clause("t.")
        return self.db.execute("""
            UPDATE tasks SET status='running', started=?
            WHERE id=(SELECT t.id FROM tasks t LEFT JOIN schedules s ON t.schedule_id=s.id
                      WHERE t.status='queued' AND t.due<=? AND s.auto_pause_reason IS NULL""" + role_clause + """
                        AND (t.conv_key IS NULL OR NOT EXISTS (
                            SELECT 1 FROM tasks p WHERE p.conv_key=t.conv_key
                              AND p.status='awaiting_approval' AND p.id<t.id))
                      ORDER BY t.due,t.id LIMIT 1)
            RETURNING id, task, conv_key, data_class, run_id
        """, (now, now, *role_args)).fetchone()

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
            role_clause, role_args = self.role_clause()
            row = self.db.execute("""UPDATE tasks SET status=?,finished=?,result=?,error=?,error_code=?
                WHERE id=? AND status IN ('running','awaiting_approval')""" + role_clause + " RETURNING schedule_id",
                                  (status, now, result, error, error_code, task_id, *role_args)).fetchone()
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
                           now: float, run_id=None, step_id=None, plan_revision=None,
                           input_digest=None, amount_cap=None, currency=None) -> int:
        """Move a running task to awaiting_approval and record one pending request."""
        with self.write_transaction():
            if self.role and self.db.execute("SELECT 1 FROM tasks WHERE id=? AND queue_role=? AND status='running'", (task_id,self.role)).fetchone() is None:
                raise RuntimeError("Task does not belong to this running queue")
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
                 candidate_model,candidate_fingerprint,reason,context_scope,fee_info,created_at,expires_at,
                 run_id,step_id,plan_revision,input_digest,amount_cap,currency)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                    task_id, channel, thread_ts, user_id, app_id, team_id, bot_id,
                    candidate.alias, candidate.model, candidate.fingerprint(), reason, context_scope,
                    candidate.fee_info or "费用未知", now, now + self.approval_timeout,
                    run_id, step_id, plan_revision, input_digest, amount_cap, currency))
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
            if self.role is None:
                rows = self.db.execute("SELECT id,task_id FROM approvals WHERE status='pending' AND expires_at<=?", (now,)).fetchall()
            else:
                rows = self.db.execute("""SELECT a.id,a.task_id FROM approvals a JOIN tasks t ON t.id=a.task_id
                    WHERE a.status='pending' AND a.expires_at<=? AND t.queue_role=?""", (now,self.role)).fetchall()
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
        role_clause, role_args = self.role_clause()
        self.db.execute("""
            UPDATE tasks SET status='interrupted', finished=?, error='Worker stopped',
                             error_code='interrupted'
            WHERE status='running'
        """ + role_clause, (time.time(), *role_args))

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
