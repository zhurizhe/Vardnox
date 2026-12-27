"""One foreground consumer per home. Idle ticks never enter the harness."""

import fcntl
import json
import sys
import time
from contextlib import suppress
from pathlib import Path

from ._task_files import recover_task_files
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
                    entered = execute(home, state, harness, job, timeout,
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
