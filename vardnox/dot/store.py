"""Trusted Dot intake and bindings. All writes join the caller's short transaction."""

import json
import re
import time
import uuid

from ..core import outbox
from . import enabled


def migrate(db):
    statements = (
        """CREATE TABLE dot_sessions(owner TEXT NOT NULL, scope TEXT NOT NULL,
           branch INTEGER NOT NULL DEFAULT 1, thread TEXT, fingerprint TEXT,
           PRIMARY KEY(owner,scope))""",
        """CREATE TABLE dot_inbox(id INTEGER PRIMARY KEY AUTOINCREMENT,
           owner TEXT NOT NULL, scope TEXT NOT NULL, event_id TEXT NOT NULL,
           branch INTEGER NOT NULL, text TEXT NOT NULL, channel TEXT NOT NULL,
           thread_ts TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
           response TEXT, error TEXT, delivery_id INTEGER, native_thread TEXT,
           native_turn TEXT, control TEXT, target INTEGER, consumed INTEGER NOT NULL DEFAULT 0,
           created REAL NOT NULL, finished REAL, UNIQUE(owner,event_id))""",
        """CREATE TABLE dot_attempts(id INTEGER PRIMARY KEY AUTOINCREMENT,
           inbox_id INTEGER UNIQUE NOT NULL, day TEXT NOT NULL, charged_at REAL NOT NULL,
           outcome TEXT NOT NULL DEFAULT 'started', error_code TEXT, finished_at REAL)""",
        """CREATE TABLE dot_owners(kind TEXT NOT NULL, record_id INTEGER NOT NULL,
           owner TEXT NOT NULL, scope TEXT NOT NULL, PRIMARY KEY(kind,record_id))""",
        "CREATE INDEX dot_pending ON dot_inbox(status,id)",
        """CREATE TABLE dot_task_meta(task_id INTEGER PRIMARY KEY, version INTEGER NOT NULL DEFAULT 1,
           execution_mode TEXT NOT NULL DEFAULT 'harness', script_version TEXT,
           notify TEXT NOT NULL DEFAULT 'always', origin_inbox INTEGER NOT NULL,
           cancel_requested INTEGER NOT NULL DEFAULT 0, schedule_window REAL,
           supplement TEXT NOT NULL DEFAULT '', allow_scripts INTEGER NOT NULL DEFAULT 0,
           on_exception INTEGER NOT NULL DEFAULT 0)""",
        """CREATE TABLE dot_schedule_meta(schedule_id INTEGER PRIMARY KEY,
           version INTEGER NOT NULL DEFAULT 1, timezone TEXT NOT NULL, fold INTEGER,
           status TEXT NOT NULL DEFAULT 'active', notify TEXT NOT NULL DEFAULT 'always',
           execution_mode TEXT NOT NULL DEFAULT 'harness', script_version TEXT,
           catch_up TEXT NOT NULL DEFAULT 'coalesce', origin_inbox INTEGER NOT NULL,
           result_digest TEXT, coalesced_through REAL, asset_refs TEXT NOT NULL DEFAULT '{}', allow_scripts INTEGER NOT NULL DEFAULT 0,
           on_exception INTEGER NOT NULL DEFAULT 0)""",
        """CREATE TABLE dot_schedule_exceptions(schedule_id INTEGER NOT NULL,
           original_due REAL NOT NULL, action TEXT NOT NULL, due REAL,
           PRIMARY KEY(schedule_id,original_due))""",
        """CREATE TABLE dot_schedule_windows(schedule_id INTEGER NOT NULL,
           original_due REAL NOT NULL, due REAL NOT NULL, schedule_version INTEGER NOT NULL,
           task_id INTEGER, status TEXT NOT NULL,
           PRIMARY KEY(schedule_id,original_due))""",
        """CREATE TABLE dot_operations(id INTEGER PRIMARY KEY AUTOINCREMENT,
           inbox_id INTEGER NOT NULL, call_id TEXT NOT NULL, name TEXT NOT NULL,
           digest TEXT NOT NULL, receipt TEXT NOT NULL, created REAL NOT NULL,
           UNIQUE(inbox_id,call_id), UNIQUE(inbox_id,name,digest))""",
        """CREATE TABLE dot_delivery_owners(delivery_id INTEGER PRIMARY KEY,
           owner TEXT NOT NULL, scope TEXT NOT NULL)""",
        """CREATE TABLE dot_approvals(id INTEGER PRIMARY KEY AUTOINCREMENT,
           operation_id INTEGER NOT NULL UNIQUE, payload TEXT NOT NULL, expires REAL NOT NULL,
           delivery_id INTEGER, status TEXT NOT NULL DEFAULT 'pending', decided REAL)""",
        """CREATE TABLE dot_operation_calls(inbox_id INTEGER NOT NULL, call_id TEXT NOT NULL,
           operation_id INTEGER NOT NULL, PRIMARY KEY(inbox_id,call_id))""",
        """CREATE TABLE dot_job_runs(task_id INTEGER PRIMARY KEY,
           stage TEXT NOT NULL DEFAULT 'claimed', native_thread TEXT, native_turn TEXT,
           attempt_id INTEGER, supplement_seen INTEGER NOT NULL DEFAULT 0,
           progress_count INTEGER NOT NULL DEFAULT 0, delivery_id INTEGER,
           closed INTEGER NOT NULL DEFAULT 0)""",
        """CREATE TABLE dot_script_versions(version TEXT PRIMARY KEY,
           owner TEXT NOT NULL, scope TEXT NOT NULL, task_id INTEGER, origin_inbox INTEGER NOT NULL,
           name TEXT NOT NULL, description TEXT NOT NULL, code TEXT NOT NULL,
           input TEXT, data_ref TEXT, digest TEXT NOT NULL, created REAL NOT NULL,
           validated_run INTEGER)""",
        """CREATE TABLE dot_script_runs(id INTEGER PRIMARY KEY AUTOINCREMENT,
           version TEXT NOT NULL, owner TEXT NOT NULL, scope TEXT NOT NULL, task_id INTEGER,
           source TEXT NOT NULL, call_id TEXT NOT NULL, digest TEXT NOT NULL,
           input_digest TEXT NOT NULL, testing INTEGER NOT NULL, created REAL NOT NULL,
           status TEXT NOT NULL DEFAULT 'running', receipt TEXT NOT NULL DEFAULT '{}',
           UNIQUE(source,call_id))""",
        """CREATE TABLE dot_memory_versions(id INTEGER PRIMARY KEY AUTOINCREMENT,
           owner TEXT NOT NULL, scope TEXT NOT NULL, key TEXT NOT NULL,
           version INTEGER NOT NULL, value TEXT, status TEXT NOT NULL,
           certainty TEXT NOT NULL, source_kind TEXT NOT NULL, source_ref TEXT NOT NULL,
           evidence TEXT NOT NULL, origin_inbox INTEGER NOT NULL,
           previous_id INTEGER, created REAL NOT NULL,
           UNIQUE(owner,scope,key,version))""",
        "ALTER TABLE dot_task_meta ADD COLUMN asset_refs TEXT NOT NULL DEFAULT '{}'",
    )
    for sql in statements:
        db.execute(sql)
    db.execute("PRAGMA user_version=8")


def migrate_v9(db):
    """Trusted management layer: leases, run history, effects, grants, job registry."""
    statements = (
        "ALTER TABLE dot_task_meta ADD COLUMN priority TEXT NOT NULL DEFAULT 'normal'",
        "ALTER TABLE dot_task_meta ADD COLUMN pause_requested INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE dot_task_meta ADD COLUMN paused_from TEXT",
        "ALTER TABLE dot_schedule_meta ADD COLUMN priority TEXT NOT NULL DEFAULT 'normal'",
        """CREATE TABLE dot_runs(id INTEGER PRIMARY KEY AUTOINCREMENT,
           task_id INTEGER NOT NULL, attempt_no INTEGER NOT NULL DEFAULT 1,
           executor TEXT NOT NULL DEFAULT 'harness',
           lease_gen INTEGER NOT NULL DEFAULT 1, lease_until REAL,
           status TEXT NOT NULL DEFAULT 'claimed', stage TEXT NOT NULL DEFAULT 'claimed',
           native_thread TEXT, native_turn TEXT,
           progress TEXT, progress_at REAL, progress_count INTEGER NOT NULL DEFAULT 0,
           checkpoint TEXT, supplement_seen INTEGER NOT NULL DEFAULT 0,
           delivery_id INTEGER, result TEXT, error_code TEXT, claim_actor TEXT,
           started REAL, finished REAL, closed INTEGER NOT NULL DEFAULT 0,
           created REAL NOT NULL, updated REAL NOT NULL)""",
        "CREATE INDEX dot_runs_task ON dot_runs(task_id, id)",
        """CREATE UNIQUE INDEX dot_runs_active ON dot_runs(task_id)
           WHERE status IN ('claimed','running','paused')""",
        "ALTER TABLE dot_job_runs ADD COLUMN run_id INTEGER",
        "ALTER TABLE call_attempts ADD COLUMN run_id INTEGER",
        "CREATE INDEX dot_attempts_run ON call_attempts(task_id, run_id)",
        """CREATE TABLE dot_effects(business_key TEXT PRIMARY KEY,
           run_id INTEGER, task_id INTEGER, digest TEXT NOT NULL, intent TEXT NOT NULL,
           status TEXT NOT NULL DEFAULT 'intended', receipt TEXT, error_code TEXT,
           created REAL NOT NULL, updated REAL NOT NULL)""",
        """CREATE TABLE dot_grants(id INTEGER PRIMARY KEY AUTOINCREMENT,
           subject TEXT NOT NULL, kind TEXT NOT NULL, record_id INTEGER NOT NULL,
           action TEXT NOT NULL, granted REAL NOT NULL, revoked REAL,
           UNIQUE(subject, kind, record_id, action))""",
        """CREATE TABLE dot_external_jobs(job_key TEXT PRIMARY KEY,
           host TEXT NOT NULL, scope TEXT NOT NULL, unit TEXT NOT NULL,
           unit_kind TEXT NOT NULL CHECK(unit_kind IN ('timer','service')),
           owner TEXT NOT NULL, actions TEXT NOT NULL DEFAULT '[]',
           watch_only INTEGER NOT NULL DEFAULT 0, managed_by TEXT NOT NULL DEFAULT 'systemd',
           version INTEGER NOT NULL DEFAULT 1, registered REAL NOT NULL)""",
        """CREATE TABLE dot_external_job_state(job_key TEXT PRIMARY KEY,
           observed REAL, data TEXT, error TEXT)""",
        """CREATE TABLE dot_external_job_ops(id INTEGER PRIMARY KEY AUTOINCREMENT,
           job_key TEXT NOT NULL, action TEXT NOT NULL, digest TEXT NOT NULL,
           request_id INTEGER, state TEXT NOT NULL DEFAULT 'requested', detail TEXT,
           before TEXT, after TEXT, created REAL NOT NULL, updated REAL NOT NULL)""",
        """CREATE TABLE dot_source_map(source TEXT NOT NULL, kind TEXT NOT NULL,
           old_id INTEGER NOT NULL, new_kind TEXT NOT NULL, new_id INTEGER NOT NULL,
           digest TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'imported',
           imported REAL NOT NULL, PRIMARY KEY(source, kind, old_id))""",
        """CREATE TABLE dot_ledger_import(source TEXT NOT NULL, ledger TEXT NOT NULL,
           day TEXT NOT NULL, used INTEGER NOT NULL, imported REAL NOT NULL,
           PRIMARY KEY(source, ledger, day))""",
        """CREATE TABLE dot_read_audit(id INTEGER PRIMARY KEY AUTOINCREMENT,
           owner TEXT, tool TEXT, detail TEXT, created REAL NOT NULL)""",
    )
    for sql in statements:
        db.execute(sql)
    db.execute("PRAGMA user_version=9")


def migrate_v10(db):
    """Append-only native request receipts; never backfill unknown provider usage."""
    db.execute("""CREATE TABLE dot_upstream_requests(
        id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL UNIQUE,
        role TEXT NOT NULL CHECK(role IN ('chat','research')),
        attempt_id INTEGER NOT NULL, inbox_id INTEGER, task_id INTEGER, run_id INTEGER,
        model TEXT NOT NULL, status TEXT NOT NULL,
        http_status INTEGER, response_id TEXT, input_tokens INTEGER, output_tokens INTEGER,
        created REAL NOT NULL, finished REAL,
        CHECK ((role='chat' AND inbox_id IS NOT NULL AND task_id IS NULL AND run_id IS NULL)
            OR (role='research' AND inbox_id IS NULL AND task_id IS NOT NULL)))""")
    db.execute("CREATE INDEX dot_upstream_inbox ON dot_upstream_requests(inbox_id,id)")
    db.execute("CREATE INDEX dot_upstream_task ON dot_upstream_requests(task_id,id)")
    db.execute("PRAGMA user_version=10")


def _table_sql(db, table):
    row = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    if row is None:
        raise RuntimeError('missing table ' + table)
    return row[0]


def _replace_check(db, table, old, new):
    """Rebuild one table with a widened CHECK, preserving rows, ids and indexes."""
    sql = _table_sql(db, table)
    if new in sql:
        return
    if old not in sql:
        raise RuntimeError('unexpected schema for ' + table)
    indexes = [r[0] for r in db.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL", (table,))]
    columns = [r[1] for r in db.execute(f'PRAGMA table_info("{table}")')]
    col_list = ','.join('"' + name + '"' for name in columns)
    before = db.execute(f"SELECT count(*) FROM \"{table}\"").fetchone()[0]
    old_name = '__old_' + table
    for statement in indexes:
        name = statement.split(' ON ')[0].split('INDEX ')[-1].strip().strip('"')
        db.execute(f'DROP INDEX IF EXISTS "{name}"')
    db.execute(f'ALTER TABLE "{table}" RENAME TO "{old_name}"')
    db.execute(sql.replace(old, new))
    db.execute(f'INSERT INTO "{table}"({col_list}) SELECT {col_list} FROM "{old_name}"')
    db.execute(f'DROP TABLE "{old_name}"')
    for statement in indexes:
        db.execute(statement)
    after = db.execute(f"SELECT count(*) FROM \"{table}\"").fetchone()[0]
    if before != after:
        raise RuntimeError('row count changed during schema upgrade: ' + table)


def migrate_v11(db):
    """Restricted development executor: third role queue, cards, workspaces, evidence."""
    _replace_check(db, 'tasks',
                   "CHECK(queue_role IN ('research','chat'))",
                   "CHECK(queue_role IN ('research','chat','development'))")
    _replace_check(db, 'dot_upstream_requests',
                   "CHECK(role IN ('chat','research'))",
                   "CHECK(role IN ('chat','research','development'))")
    _replace_check(db, 'dot_upstream_requests',
                   "OR (role='research' AND inbox_id IS NULL AND task_id IS NOT NULL)",
                   "OR (role IN ('research','development') AND inbox_id IS NULL AND task_id IS NOT NULL)")
    statements = (
        """CREATE TABLE IF NOT EXISTS dot_dev_repos(repo_id TEXT PRIMARY KEY, mirror_path TEXT NOT NULL,
           commit_sha TEXT NOT NULL, tree_sha TEXT NOT NULL, source_commit TEXT,
           registered REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS dot_dev_cards(spec_id TEXT NOT NULL, revision INTEGER NOT NULL,
           owner TEXT NOT NULL, scope TEXT NOT NULL, digest TEXT NOT NULL, card TEXT NOT NULL,
           preview_digest TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL,
           status TEXT NOT NULL DEFAULT 'prepared' CHECK(status IN ('prepared','consumed','expired')),
           consumed_task INTEGER, PRIMARY KEY(spec_id, revision))""",
        """CREATE TABLE IF NOT EXISTS dot_dev_defs(task_id INTEGER NOT NULL, revision INTEGER NOT NULL,
           spec_id TEXT NOT NULL, spec_digest TEXT NOT NULL, card TEXT NOT NULL,
           workspace_id TEXT NOT NULL, branch TEXT NOT NULL, repo_id TEXT NOT NULL,
           commit_sha TEXT NOT NULL, tree_sha TEXT NOT NULL, approval_ref INTEGER,
           created REAL NOT NULL, PRIMARY KEY(task_id, revision))""",
        """CREATE TABLE IF NOT EXISTS dot_dev_workspaces(workspace_id TEXT PRIMARY KEY, task_id INTEGER,
           spec_digest TEXT, repo_id TEXT NOT NULL, commit_sha TEXT NOT NULL, branch TEXT NOT NULL,
           path TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'reserved'
           CHECK(status IN ('reserved','prepared','sealed','isolated','cleaned')),
           created REAL NOT NULL, updated REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS dot_dev_blobs(digest TEXT PRIMARY KEY, content BLOB NOT NULL,
           size INTEGER NOT NULL, created REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS dot_dev_checks(name TEXT NOT NULL, digest TEXT NOT NULL,
           path TEXT NOT NULL, registered REAL NOT NULL, PRIMARY KEY(name,digest))""",
        """CREATE TABLE IF NOT EXISTS dot_dev_evidence(run_id INTEGER NOT NULL, candidate_digest TEXT NOT NULL,
           task_id INTEGER NOT NULL, baseline_commit TEXT NOT NULL, baseline_tree TEXT NOT NULL,
           manifest TEXT NOT NULL, diff TEXT NOT NULL, diff_digest TEXT NOT NULL,
           commands TEXT NOT NULL, report TEXT NOT NULL, sealed REAL NOT NULL,
           PRIMARY KEY(run_id, candidate_digest))""",
        """CREATE TABLE IF NOT EXISTS dot_dev_reviews(id INTEGER PRIMARY KEY AUTOINCREMENT,
           task_id INTEGER NOT NULL, candidate_digest TEXT NOT NULL, reviewer TEXT NOT NULL,
           decision TEXT NOT NULL CHECK(decision IN ('accepted','rejected')),
           reason TEXT, receipt TEXT NOT NULL, created REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS dev_policy_state(id INTEGER PRIMARY KEY CHECK(id=1),
           failure_count INTEGER NOT NULL DEFAULT 0, last_failure_task_id INTEGER,
           pause_reason TEXT, pause_task_id INTEGER, clock_paused INTEGER NOT NULL DEFAULT 0,
           last_day TEXT, failure_threshold INTEGER NOT NULL DEFAULT 3,
           daily_call_limit INTEGER NOT NULL DEFAULT 10)""",
        "INSERT OR IGNORE INTO dev_policy_state(id) VALUES(1)",
        """CREATE TABLE IF NOT EXISTS dev_policy_days(day TEXT PRIMARY KEY, used INTEGER NOT NULL DEFAULT 0,
           exhaustion_recorded INTEGER NOT NULL DEFAULT 0)""",
        """CREATE TABLE IF NOT EXISTS dev_policy_events(id INTEGER PRIMARY KEY AUTOINCREMENT,
           utc_time TEXT NOT NULL, type TEXT NOT NULL, task_id INTEGER, schedule_id INTEGER,
           error_code TEXT, count INTEGER, limit_value INTEGER, reason TEXT NOT NULL,
           hint TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS dev_model_cooldowns(pool_key TEXT PRIMARY KEY, until REAL,
           reason TEXT NOT NULL, updated REAL NOT NULL)""",
    )
    columns = {r[1] for r in db.execute('PRAGMA table_info(dot_approvals)')}
    if 'preview_delivery' not in columns:
        db.execute("ALTER TABLE dot_approvals ADD COLUMN preview_delivery INTEGER")
    if 'preview_digest' not in columns:
        db.execute("ALTER TABLE dot_approvals ADD COLUMN preview_digest TEXT")
    for sql in statements:
        db.execute(sql)
    db.execute("PRAGMA user_version=11")


def owner_key(binding, channel):
    if len(binding) != 4 or not all(isinstance(s, str) and s for s in (*binding, channel)):
        raise ValueError("invalid binding")
    return json.dumps([*binding, channel], separators=(",", ":"))


def binding_for(owner):
    values = json.loads(owner)
    if not isinstance(values, list) or len(values) != 5 or not all(isinstance(v, str) and v for v in values):
        raise ValueError("invalid binding")
    return tuple(values[:4]), values[4]


def authorised(home, owner):
    from ..core.governance import read_config
    config = read_config(home)
    if not enabled(config):
        return False
    binding, channel = binding_for(owner)
    if binding == ("local",) * 4 and channel == "local":
        return True
    from ..slack import load_slack_config
    slack = load_slack_config(config)
    return bool(slack and binding[:3] == (slack.app_id, slack.team_id, slack.user_id)
                and channel.startswith("D"))


def deliver(state, row, event_id, text, *, full=True, now=None, task_id=None):
    """One durable, owner-bound channel for turns, approvals, receipts and jobs."""
    now = time.time() if now is None else now
    binding, channel = binding_for(row["owner"])
    truncated = len(text) > 4000
    visible = text[:3980] + "\n（回复已截短。）" if truncated else text
    delivery = outbox.create_delivery(state.db, task_id=task_id, event_id=event_id,
        binding=binding, channel=channel, thread_ts=row["thread_ts"], category="dot",
        payload=visible, display_kind="full" if full and not truncated else "partial", now=now)
    if delivery is None:
        raise RuntimeError("Missing delivery outbox")
    state.db.execute("INSERT OR IGNORE INTO dot_delivery_owners VALUES(?,?,?)",
                     (delivery, row["owner"], row["scope"]))
    return delivery


def reply(state, row, text, *, full=False, now=None):
    now = time.time() if now is None else now
    identity = json.dumps([row["owner"], row["event_id"]], separators=(",", ":"))
    delivery = deliver(state, row, "dot:" + identity, text, full=full, now=now)
    state.db.execute("""UPDATE dot_inbox SET response=(SELECT payload FROM deliveries WHERE id=?),
                     delivery_id=?,finished=? WHERE id=?""", (delivery, delivery, now, row["id"]))
    return delivery


def ingest(home, state, owner, scope, event_id, text, *, channel=None, thread_ts=""):
    """Persist trusted, verbatim input. Returns an existing ID for an event retry."""
    if not authorised(home, owner):
        raise ValueError("unauthorised")
    _, bound_channel = binding_for(owner)
    if channel is not None and channel != bound_channel:
        raise ValueError("invalid channel")
    if not all(isinstance(v, str) and v for v in (scope, event_id, text)):
        raise ValueError("invalid input")
    with state.write_transaction():
        old = state.db.execute("SELECT id FROM dot_inbox WHERE owner=? AND event_id=?",
                               (owner, event_id)).fetchone()
        if old:
            return old[0]
        state.db.execute("INSERT OR IGNORE INTO dot_sessions(owner,scope) VALUES(?,?)", (owner, scope))
        if text.strip() == "新对话":
            state.db.execute("UPDATE dot_sessions SET branch=branch+1,thread=NULL,fingerprint=NULL WHERE owner=? AND scope=?", (owner, scope))
        branch = state.db.execute("SELECT branch FROM dot_sessions WHERE owner=? AND scope=?", (owner, scope)).fetchone()[0]
        control = ("interrupt" if text.strip() == "中断" else
                   "steer" if text.startswith("补充 ") and text[3:].strip() else None)
        target = None
        if control:
            active = state.db.execute("SELECT id FROM dot_inbox WHERE owner=? AND scope=? AND branch=? AND status='running' ORDER BY id LIMIT 1", (owner, scope, branch)).fetchone()
            target = active[0] if active else None
        now = time.time()
        cur = state.db.execute("""INSERT INTO dot_inbox(owner,scope,event_id,branch,text,channel,
            thread_ts,control,target,created) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (owner, scope, event_id, branch, text, bound_channel, thread_ts, control, target, now))
        row = state.db.execute("SELECT * FROM dot_inbox WHERE id=?", (cur.lastrowid,)).fetchone()
        from .tools import Toolbox
        query = re.fullmatch(r"状态(?: #([1-9][0-9]{0,17}))?", text.strip())
        decision = re.fullmatch(r"(批准|拒绝)操作 #([1-9][0-9]{0,17})", text.strip())
        response = None
        if decision:
            from .approval import decide
            response = decide(home, state, row, int(decision[2]), decision[1] == "批准", now)
        elif query:
            toolbox = Toolbox(home, state, owner, scope)
            result = toolbox.dispatch("vardnox_tasks" if query[1] else "vardnox_status",
                                      {"id": int(query[1])} if query[1] else {}, "offline")
            response = json.dumps(result, ensure_ascii=False)
        elif text.strip() == "新对话":
            response = "已开始新对话。"
        elif control:
            response = "已请求中断。" if target and control == "interrupt" else "已接收补充。" if target else "当前没有进行中的轮次。"
        if response is not None:
            state.db.execute("UPDATE dot_inbox SET status='control' WHERE id=?", (row["id"],))
            reply(state, row, response, now=now)
        return row["id"]


def local_input(home, state, text, *, scope="main", event_id=None):
    """CLI simulation uses the same intake and queue as Slack."""
    return ingest(home, state, owner_key(("local",) * 4, "local"), scope,
                  event_id or uuid.uuid4().hex, text)
