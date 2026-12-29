"""One foreground consumer per home. Idle ticks never enter the harness."""

import fcntl
import json
import sys
import time
from contextlib import suppress
from pathlib import Path

from ._task_files import recover_task_files
from .browser import load_browser_config, session_slot
from .errors import TaskFailure
from .governance import bound_timeout, execution_timeout, read_config
from .policy import load_policy
from .state import State
from .supervisor import HarnessLoader, execute


def report_events(state, after):
    """Best effort terminal/journal output after the durable transaction commits."""
    events = state.policy.events(after=after)
    for event in events:
        with suppress(OSError):
            print("policy: " + json.dumps(event), file=sys.stderr)
    return events[-1]["id"] if events else after


def work(home: Path, state: State, load_harness: HarnessLoader, *, once: bool) -> None:
    with (home / "runtime/worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("A worker already owns this home") from None
        recover_task_files(home, lock.fileno())
        state.recover()
        config = read_config(home)
        execution_timeout(config)
        load_policy(config)
        binding, browser_binding = config.get("harness"), config.get("browser")
        harness = None
        cursor = state.db.execute("SELECT coalesce(max(id),0) FROM policy_events").fetchone()[0]
        announced = None
        while True:
            current = read_config(home)
            execution_timeout(current)
            settings = load_policy(current)
            with state.write_transaction():
                now = time.time()
                state.policy.configure(settings, now)
                reasons = state.policy.reasons(now)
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
            if harness is None:
                harness = load_harness(current)
            harness.check()
            with state.write_transaction():
                now = time.time()
                # Recheck after preflight and a possible writer-lock wait.
                latest = read_config(home)
                timeout = bound_timeout(latest, binding, browser_binding)
                state.policy.configure(load_policy(latest), now)
                if state.policy.reasons(now):
                    job = None
                else:
                    # A pending paid-fallback request nobody answered must not
                    # block its conversation forever: expire it on this tick.
                    state.expire_approvals(now)
                    state.materialize(now)
                    # Preserve the existing rollback boundary for policy/config
                    # changes made during cron calculation/materialization.
                    latest = read_config(home)
                    timeout = bound_timeout(latest, binding, browser_binding)
                    state.policy.configure(load_policy(latest), now)
                    job = state.claim(now)
            cursor = report_events(state, cursor)
            if job is not None:
                try:
                    entered = _run_claimed(home, state, harness, job, timeout,
                                           lock_fd=lock.fileno(), config=config)
                finally:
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
