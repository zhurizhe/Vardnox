"""One foreground consumer per home. Idle ticks never enter the harness."""

import fcntl
import time
from pathlib import Path

from .governance import execution_timeout, read_config
from .state import State
from .supervisor import HarnessLoader, execute


def work(home: Path, state: State, load_harness: HarnessLoader, *, once: bool) -> None:
    with (home / "runtime/worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("A worker already owns this home") from None
        state.recover()
        harness = None
        while True:
            config = read_config(home)
            timeout = execution_timeout(config)
            if harness is None:
                binding = config.get("harness")
                harness = load_harness(config)
            elif config.get("harness") != binding:
                raise RuntimeError("Harness configuration changed. Restart the worker.")
            harness.check()
            now = time.time()
            state.materialize(now)
            job = state.claim(now)
            if job is not None:
                execute(home, state, harness, job, timeout, lock_fd=lock.fileno())
            if once:
                return
            if job is None:
                time.sleep(2)
