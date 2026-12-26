"""One foreground consumer per home. Idle ticks never enter the harness."""

import fcntl
import time
from pathlib import Path

from ._task_files import recover_task_files
from .governance import current_timeout, execution_timeout, read_config
from .state import State
from .supervisor import HarnessLoader, execute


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
        binding = config.get("harness")
        browser_binding = config.get("browser")
        harness = load_harness(config)
        while True:
            harness.check()
            with state.write_transaction():
                now = time.time()
                state.materialize(now)
                # Check after preflight, lock waits and cron calculation. On failure
                # roll back new jobs and schedule advances together.
                timeout = current_timeout(home, binding, browser_binding)
                job = state.claim(now)
            if job is not None:
                execute(home, state, harness, job, timeout, lock_fd=lock.fileno())
            if once:
                return
            if job is None:
                time.sleep(2)
