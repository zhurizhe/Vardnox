"""Dot owns a role only while its database-local lock is held."""

from contextlib import closing, contextmanager
import fcntl
import json
import os
import shutil
import threading
import time

from ..core import outbox, service_state
from ..core.governance import read_config
from ..core.policy import load_policy
from ..core.state import State
from ..editions.app_server import NativeError
from ..home import initialize
from . import background, executors, management, native, session, store
from .tools import Toolbox

LOCAL = store.owner_key(("local",) * 4, "local")


def init_home(home, executable=None):
    path = home / "config.toml"
    if path.exists() and not store.enabled(read_config(home)):
        raise ValueError("Existing legacy home. Use a separate Dot home or migrate a stopped copy.")
    info = initialize(home, harness_executable=executable)
    if info["config_created"]:
        with path.open("a", encoding="utf-8") as f:
            f.write('''
[dot]
enabled = true
# Set an operator-verified route, then separately enable execution above.
# model = "..."
# base_url = "https://.../v1"
# billing = "free"   # only when paid overage is impossible
# permissions = ["tasks", "schedules", "scripts", "memory", "data"]
''')
    State(home).db.close()
    print(f"Dot home: {home}\nReview config.toml. Check the route with vardnox check.")


@contextmanager
def _service_tx(home, state):
    if getattr(state, 'restricted', False):
        manager = management.Management(home, state)
        try:
            with manager.transaction() as db:
                yield db
        finally:
            manager.close()
    else:
        with state.write_transaction():
            yield state.db


@contextmanager
def owned(home, state, role):
    if role not in ("chat", "research") or state.role not in (None, role):
        raise ValueError("Wrong task_queue role")
    key = "worker-" + role
    with (state.database.parent / (key + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BlockingIOError(f"Another {role} worker is active") from None
        gen = service_state.new_generation()
        with _service_tx(home, state) as db:
            service_state.record(db, key, gen, pid=os.getpid())
        pulse = service_state.Heartbeat(home, gen, database=state.database, role=key)
        pulse.start()
        try:
            yield gen
        finally:
            pulse.close()
            with _service_tx(home, state) as db:
                service_state.mark_stopped(db, key, gen)


def recover_chat(home, state):
    """A disconnected native turn may have committed tools. Reconcile instead of replay."""
    with state.write_transaction():
        for row in state.db.execute("SELECT * FROM dot_inbox WHERE status='running'").fetchall():
            now = time.time()
            state.db.execute("""UPDATE dot_inbox SET status='needs_review',error='restart',
                finished=? WHERE id=?""", (now, row["id"]))
            state.db.execute("""UPDATE dot_attempts SET outcome='needs_review',finished_at=?
                WHERE inbox_id=?""", (now, row["id"]))
            if not row["delivery_id"] and store.authorised(home, row["owner"]):
                store.reply(state, row, "上一轮执行中断，已生效的操作需核对。为避免重复，本轮未重试。")


def _work_role(home, state, role, once, stop):
    with owned(home, state, role) as generation:
        (recover_chat if role == 'chat' else background.recover)(home, state)
        while not stop.is_set() and store.enabled(read_config(home)):
            done = (session.process_one(home, state, stop=stop) if role == 'chat' else
                    background.process_one(home, state, generation=generation, stop=stop))
            if once:
                return
            if done is None:
                stop.wait(.25)


def work(home, state, *, once, role=None):
    """One home runs two independent slots; split homes keep their pinned role."""
    role = role or state.role
    stop = threading.Event()
    config = read_config(home)
    server = None
    if executors.enabled(config):
        if role is not None:
            raise ValueError('Isolated executors require the trusted worker without --role')
        server = executors.start_server(home, config)
    try:
        return _work(home, state, once, role, stop)
    finally:
        if server is not None:
            executors.stop_server(home, server)


def _work(home, state, once, role, stop):
    if role is not None:
        return _work_role(home, state, role, once, stop)
    failures = []

    def research():
        try:
            other = State(home, restricted=True)
            with closing(other.db):
                _work_role(home, other, 'research', once, stop)
        except BaseException as exc:
            failures.append(exc)
            stop.set()

    thread = threading.Thread(target=research, name='vardnox-research')
    thread.start()
    try:
        _work_role(home, state, 'chat', once, stop)
    except BaseException:
        stop.set()
        raise
    finally:
        if not once:
            stop.set()
        thread.join()
    if failures:
        raise failures[0]


def ask(home, state, text, scope):
    if state.role == "research":
        raise ValueError("Use the chat home for this command")
    ident = store.local_input(home, state, text, scope=scope)
    expires = time.monotonic() + 20 + read_config(home).get("timeout_seconds", 120)
    while True:
        row = state.db.execute("SELECT * FROM dot_inbox WHERE id=?", (ident,)).fetchone()
        if row["status"] not in ("queued", "running"):
            break
        if time.monotonic() > expires:
            raise RuntimeError(f"Still waiting for input #{ident}. Do not resubmit.")
        try:
            with owned(home, state, "chat"):
                recover_chat(home, state)
                session.process_one(home, state)
        except BlockingIOError:
            time.sleep(.1)
    for approval in state.db.execute("""SELECT d.id,d.payload FROM deliveries d
            JOIN dot_approvals a ON a.delivery_id=d.id JOIN dot_operations o ON o.id=a.operation_id
            WHERE o.inbox_id=? AND a.status='pending' AND d.state='pending' AND d.channel='local'""", (ident,)):
        print(approval["payload"], flush=True)
        outbox.mark_sent(state.db, approval["id"], f"local-approval-{ident}", time.time())
    if row["response"] is not None:
        print(row["response"], flush=True)
        with state.write_transaction():
            outbox.mark_sent(state.db, row["delivery_id"], f"local-{ident}", time.time())
    if row["status"] not in ("control", "completed"):
        raise RuntimeError("Dot turn failed: " + (row["error"] or row["status"]))


def command(home, args, app_token, bot_token):
    """Never let a Dot home reach the legacy planner, scheduler or mutating CLI."""
    cmd = args.command
    if cmd == "slack" and args.slack_command != "status":
        from ..slack import run
        return run(home, args.slack_command, app_token, bot_token)
    if cmd == "check":
        from ..slack import load_slack_config
        config = read_config(home)
        load_slack_config(config)
        load_policy(config)
        try:
            route = native.route(config)
        except NativeError as exc:
            raise ValueError("Dot route unavailable: " + exc.code) from None
        if not shutil.which(config.get("harness", {}).get("executable", "codex")):
            raise ValueError("Codex executable unavailable")
        if not os.getenv("VARDNOX_DOT_KEY"):
            raise ValueError("Missing VARDNOX_DOT_KEY")
        print(f"Dot route configured ({route['model']}, {route['billing']}). No provider call made.")
        return
    read_only = cmd in ("status", "health", "slack")
    state = State(home, migrate=not read_only,
                  restricted=(cmd == "work" and args.role == "research"))
    with closing(state.db):
        if state.db.execute("PRAGMA user_version").fetchone()[0] not in (9, 10, 11):
            raise ValueError("Initialize a Dot home first or migrate a stopped copy.")
        if cmd == "work":
            return work(home, state, once=args.once, role=args.role)
        if cmd == "ask":
            return ask(home, state, args.text, args.scope)
        if cmd == "health":
            result = Toolbox(home, state, LOCAL, "main").status()
        elif cmd == "status":
            result = state.status(args.id)
        elif cmd == "slack":
            result = [dict(r) for r in state.db.execute("""SELECT id,state,display_kind,updated
                FROM deliveries WHERE category='dot' AND channel!='local' ORDER BY id DESC LIMIT 30""")]
        elif cmd == "policy":
            if args.policy_command == "resume":
                with state.write_transaction():
                    state.policy.resume(time.time())
            result = (state.policy.events(args.after, args.limit) if args.policy_command == "events"
                      else state.policy.snapshot(time.time()))
        else:
            raise ValueError("Legacy command disabled in Dot. Use ask or an authorised management tool.")
        print(json.dumps(result, ensure_ascii=False, indent=2))
