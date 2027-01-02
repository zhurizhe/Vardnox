"""One foreground native turn, with durable intake and confirmed-visible continuation."""

import hashlib
import json
import time

from ..core.governance import execution_timeout, read_config
from ..editions.app_server import NativeError
from . import assets, budget, executors, metering, native, store
from .tools import Toolbox


def _fingerprint(config, instructions, specs, asset_token=None):
    data = {"route": native.route(config), "harness": config.get("harness"),
            "instructions": instructions, "tools": specs, "assets": asset_token}
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def failure_report(db, inbox, code):
    """Give the caller the last committed receipt per object, even if Codex failed."""
    effects = {}
    for row in db.execute("SELECT name,receipt FROM dot_operations WHERE inbox_id=? ORDER BY id", (inbox,)):
        receipt = json.loads(row['receipt'])
        after = receipt.get('after')
        if receipt.get('changed') and isinstance(after, dict) and 'id' in after and 'status' in after:
            kind = '排期' if row['name'].startswith('vardnox_schedule_') else '任务'
            effects[f"{kind} #{after['id']}"] = f"{after['status']} (v{after['version']})"
    lines = [f"本轮未完成（{code}）。没有改用旧入口执行。"]
    if effects:
        lines.append('已提交的变更（提交时状态）')
        lines.extend(f"{key} · {value}" for key, value in effects.items())
        lines.append('请先核对这些变更，只补充未完成的部分。')
    for run in db.execute("SELECT id,status FROM dot_script_runs WHERE source=?", (f'inbox:{inbox}',)):
        lines.append(f"脚本运行 #{run['id']} · {run['status']}")
    for note in db.execute("SELECT id,version,status FROM dot_memory_versions WHERE origin_inbox=?", (inbox,)):
        lines.append(f"记忆 #{note['id']} · {note['status']} (v{note['version']})")
    return '\n'.join(lines)


def process_one(home, state, *, stop=None):
    """Process at most one queued message; worker owns the foreground lifecycle lock."""
    with state.write_transaction():
        if state.db.execute("SELECT 1 FROM dot_inbox WHERE status='running'").fetchone():
            return None
        row = state.db.execute("SELECT * FROM dot_inbox WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
        if row is None:
            return None
        row = dict(row)
        state.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (row["id"],))
    attempt = None
    try:
        config = read_config(home)
        if not store.authorised(home, row["owner"]):
            raise NativeError("permission_changed")
        try:
            timeout = execution_timeout(config)
        except ValueError:
            raise NativeError("execution_disabled") from None
        tools = Toolbox(home, state, row["owner"], row["scope"], inbox_id=row["id"], branch=row["branch"])
        instructions, tools.asset_token = assets.instructions(home, state, row['owner'], row['scope'])
        fingerprint = _fingerprint(config, instructions, tools.specs(), tools.asset_token)
        with state.write_transaction():
            session = state.db.execute("SELECT * FROM dot_sessions WHERE owner=? AND scope=?", (row["owner"], row["scope"])).fetchone()
            last = state.db.execute("""SELECT i.status,i.native_thread,d.state,d.display_kind
                FROM dot_inbox i LEFT JOIN deliveries d ON d.id=i.delivery_id
                WHERE i.owner=? AND i.scope=? AND i.branch=? AND i.id<? AND i.control IS NULL
                  AND i.status!='control' ORDER BY i.id DESC LIMIT 1""",
                (row["owner"], row["scope"], row["branch"], row["id"])).fetchone()
            thread = (session["thread"] if session["branch"] == row["branch"]
                      and session["fingerprint"] == fingerprint and last
                      and last["status"] == "completed" and last["state"] == "sent"
                      and last["display_kind"] == "full" and last["native_thread"] == session["thread"] else None)
            attempt = budget.reserve(state, config, inbox_id=row["id"])
        if last and not thread:
            instructions += "\nConversation gap: an earlier turn cannot safely be resumed. Its hidden or unconfirmed answer is unavailable. Tell the user if missing context matters."

        def started(native_thread, turn):
            with state.write_transaction():
                state.db.execute("UPDATE dot_inbox SET native_thread=?,native_turn=? WHERE id=? AND status='running'", (native_thread, turn, row["id"]))

        def control():
            if (stop is not None and stop.is_set()) or read_config(home) != config or not store.authorised(home, row["owner"]):
                return "interrupt"
            if assets.instructions(home, state, row['owner'], row['scope'])[1] != tools.asset_token:
                return 'interrupt'
            with state.write_transaction():
                item = state.db.execute("SELECT id,control,text FROM dot_inbox WHERE target=? AND owner=? AND scope=? AND branch=? AND consumed=0 ORDER BY id LIMIT 1", (row["id"], row["owner"], row["scope"], row["branch"])).fetchone()
                if item:
                    state.db.execute("UPDATE dot_inbox SET consumed=1 WHERE id=?", (item["id"],))
                    return "interrupt" if item["control"] == "interrupt" else ("steer", item["text"][3:])

        profile_owner = json.dumps([row["owner"], row["scope"]], separators=(",", ":"))
        with metering.transport(state, config, "chat", attempt, timeout, inbox_id=row["id"]) as metered:
            if executors.enabled(config):
                answer = executors.run_turn(home, "chat", metered, profile_owner, row["text"], thread,
                                            tools.specs(), instructions, timeout, tools.dispatch,
                                            control, started)
            else:
                with native.open_server(home, metered, "chat", profile_owner) as app:
                    answer = app.turn(row["text"], thread, tools.specs(), instructions, tools.dispatch,
                                      timeout, on_start=started, control=control)
        # Recheck authority after a turn; a concurrent revocation must not leak its answer.
        if (read_config(home) != config or not store.authorised(home, row["owner"])
                or assets.instructions(home, state, row['owner'], row['scope'])[1] != tools.asset_token):
            raise NativeError("permission_changed")
        with state.write_transaction():
            state.db.execute("UPDATE dot_inbox SET status='completed',native_thread=?,native_turn=? WHERE id=?", (answer.thread, answer.turn, row["id"]))
            state.db.execute("UPDATE dot_sessions SET thread=?,fingerprint=? WHERE owner=? AND scope=? AND branch=?", (answer.thread, fingerprint, row["owner"], row["scope"], row["branch"]))
            store.reply(state, row, answer.text, full=True)
            state.db.execute("UPDATE dot_attempts SET outcome='completed',finished_at=? WHERE id=?", (time.time(), attempt))
    except Exception as exc:
        code = exc.code if isinstance(exc, NativeError) else "harness_unavailable"
        with state.write_transaction():
            state.db.execute("UPDATE dot_inbox SET status='failed',error=? WHERE id=?", (code, row["id"]))
            state.db.execute("UPDATE dot_sessions SET thread=NULL,fingerprint=NULL WHERE owner=? AND scope=? AND branch=?", (row["owner"], row["scope"], row["branch"]))
            # Revoked identities receive no private result or status.
            if store.authorised(home, row["owner"]):
                store.reply(state, row, failure_report(state.db, row["id"], code))
            state.db.execute("UPDATE dot_attempts SET outcome='failed',error_code=?,finished_at=? WHERE id=?", (code, time.time(), attempt))
    return row["id"]
