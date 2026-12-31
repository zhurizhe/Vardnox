"""One foreground consumer per home. Idle ticks never enter the harness."""

import fcntl
import json
import os
import sqlite3
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path

from . import delegation, service_state
from ._task_files import recover_task_files
from .browser import load_browser_config, session_slot
from .errors import TaskFailure
from .governance import bound_timeout, execution_timeout, read_config
from .policy import load_policy
from .state import State
from .supervisor import HarnessLoader, execute


class _Heartbeat:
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


def report_events(state, after):
    """Best effort terminal/journal output after the durable transaction commits."""
    events = state.policy.events(after=after)
    for event in events:
        with suppress(OSError):
            print("policy: " + json.dumps(event), file=sys.stderr)
    return events[-1]["id"] if events else after


def work(home: Path, state: State, load_harness: HarnessLoader, *, once: bool) -> None:
    with (state.worker_lock or home / "runtime/worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("A worker already owns this home") from None
        generation = service_state.new_generation()
        with state.write_transaction():
            service_state.record(state.db, state.worker_role, generation, pid=os.getpid())
        pulse = _Heartbeat(home, generation, database=state.database, role=state.worker_role)
        pulse.start()
        try:
            _work_loop(home, state, load_harness, once=once, generation=generation,
                       lock_fd=lock.fileno())
        finally:
            pulse.close()
            with state.write_transaction():
                service_state.mark_stopped(state.db, state.worker_role, generation)


def _work_loop(home: Path, state: State, load_harness: HarnessLoader, *, once: bool,
               generation: str, lock_fd: int) -> None:
    recover_task_files(home, lock_fd)
    state.recover()
    try:
        delegation.recover_runs(state)
    except sqlite3.OperationalError:
        pass
    config = read_config(home)
    execution_timeout(config)
    load_policy(config)
    from .limits import load_limits
    from .isolation import load_isolation_config
    load_limits(config)
    load_isolation_config(config)
    binding, browser_binding = config.get("harness"), config.get("browser")
    queue_binding = config.get("task_queue")
    harness = None
    cursor = state.policy.cursor()
    announced = None
    while True:
        current = read_config(home)
        if current.get("task_queue") != queue_binding:
            raise RuntimeError("Task queue configuration changed. Restart the worker.")
        execution_timeout(current)
        settings = load_policy(current)
        load_limits(current)
        load_isolation_config(current)
        with state.write_transaction():
            now = time.time()
            state.policy.configure(settings, now)
            reasons = state.policy.reasons(now)
            service_state.heartbeat(state.db, state.worker_role, generation, now=now)
        cursor = report_events(state, cursor)
        if reasons:
            message = "Blocked, not executed: " + ", ".join(reasons)
            if message != announced:
                with suppress(OSError):
                    print(message)
                announced = message
            if once:
                return
            time.sleep(2)
            continue
        announced = None
        # A pure delegation run does not need the native Harness preflight.
        role_clause, role_args = state.role_clause("t.")
        next_row = state.db.execute("""SELECT t.id,t.run_id FROM tasks t
            LEFT JOIN schedules s ON t.schedule_id=s.id
            WHERE t.status='queued' AND t.due<=? AND s.auto_pause_reason IS NULL
            """ + role_clause + " ORDER BY t.due,t.id LIMIT 1", (time.time(), *role_args)).fetchone()
        needs_harness = next_row is None or next_row["run_id"] is None
        if needs_harness:
            if harness is None:
                harness = load_harness(current)
            harness.check()
        with state.write_transaction():
            now = time.time()
            # Recheck after preflight and a possible writer-lock wait.
            latest = read_config(home)
            if latest.get("task_queue") != queue_binding:
                raise RuntimeError("Task queue configuration changed. Restart the worker.")
            timeout = bound_timeout(latest, binding, browser_binding)
            load_limits(latest)
            load_isolation_config(latest)
            state.policy.configure(load_policy(latest), now)
            if state.policy.reasons(now):
                job = None
            else:
                # A pending paid-fallback request nobody answered must not
                # block its conversation forever: expire it on this tick.
                state.expire_approvals(now)
                state.materialize(now)
                try:
                    delegation.materialize_rules(state, latest, home, now)
                except sqlite3.OperationalError:
                    pass
                # Preserve the existing rollback boundary for policy/config
                # changes made during cron calculation/materialization.
                latest = read_config(home)
                if latest.get("task_queue") != queue_binding:
                    raise RuntimeError("Task queue configuration changed. Restart the worker.")
                timeout = bound_timeout(latest, binding, browser_binding)
                state.policy.configure(load_policy(latest), now)
                job = state.claim(now)
                if job is not None:
                    service_state.set_task(state.db, generation, job["id"],
                                           now + timeout, "已领取，准备执行", now=now)
        cursor = report_events(state, cursor)
        if job is not None:
            try:
                entered = _run_claimed(home, state, harness, job, timeout,
                                       lock_fd=lock_fd, config=config)
            finally:
                with state.write_transaction():
                    service_state.clear_task(state.db, generation)
                cursor = report_events(state, cursor)
            if not entered:
                with suppress(OSError):
                    print("Blocked, not executed: final policy gate")
        elif state.policy.reasons(time.time()) and once:
            with suppress(OSError):
                print("Blocked, not executed: final policy gate")
        if once:
            return
        if job is None:
            time.sleep(2)


def _cancel_browser_task(state: State, task_id: int, reason: str, *, outcome: str = "denied") -> None:
    state.finish(task_id, "cancelled", error="Browsing request not executed.",
                 error_code="browser_denied" if outcome == "denied" else "browser_unavailable",
                 browser_outcome=outcome, browser_reason=reason)


def _run_claimed(home, state, harness, job, timeout, *, lock_fd, config) -> bool:
    """Execute a claimed task, applying per-task browser authorisation.

    Restricted browser preflight is deliberately placed after claiming and
    before the attempt reservation: an unavailable browser cancels only this
    browsing task and never blocks ordinary chat or another claim.
    """
    run_id = job["run_id"] if "run_id" in job.keys() else None
    if run_id is not None:
        return delegation.execute_run(home, state, job, timeout, config=config,
                                      lock_fd=lock_fd)
    if not state.is_browser_task(job["id"]):
        return execute(home, state, harness, job, timeout, lock_fd=lock_fd, config=config)
    with state.write_transaction():
        latest = read_config(home)
        binding = state.browser_binding(job["id"], latest)
        if binding is None:
            binding = state.web_binding(job["id"], latest)
    if binding is None:
        _cancel_browser_task(state, job["id"], "authorization_changed")
        return True
    check_browser = getattr(harness, "check_browser", None)
    if check_browser is None:
        _cancel_browser_task(state, job["id"], "browser_unavailable", outcome="unavailable")
        return True
    try:
        check_browser()
    except (OSError, ValueError, RuntimeError) as exc:
        if "Restart the worker" in str(exc):
            raise  # Runtime/config changed underneath us: existing stop rule.
        with suppress(OSError):
            print(f"Browsing task #{job['id']} cancelled: browser preflight failed", file=sys.stderr)
        _cancel_browser_task(state, job["id"], "browser_unavailable", outcome="unavailable")
        return True
    try:
        limit = load_browser_config(latest).max_concurrent_sessions
    except ValueError:
        _cancel_browser_task(state, job["id"], "browser_unavailable", outcome="unavailable")
        return True
    try:
        with session_slot(home, limit):
            return execute(home, state, harness, job, timeout, lock_fd=lock_fd,
                           config=config, browser_binding=binding)
    except TaskFailure as exc:
        if exc.code == "browser_busy":
            # Slot held: no browser started and nothing charged yet.
            _cancel_browser_task(state, job["id"], "browser_busy", outcome="unavailable")
            return True
        raise
