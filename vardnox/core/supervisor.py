"""Run one claimed task. Never replay an uncertain or failed invocation."""

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from .errors import TaskFailure
from .governance import bound_timeout, compose, read_config
from .policy import load_policy
from .state import State


class Harness(Protocol):
    def check(self) -> str: ...
    def run(self, prompt: str, workspace: Path, timeout: int, *,
            lock_fd: int, home: Path) -> str: ...


HarnessLoader = Callable[[dict], Harness]


def execute(home: Path, state: State, harness: Harness, job, timeout: int, *,
            lock_fd: int, config: dict) -> bool:
    try:
        try:
            prompt = compose(home, job["task"])
        except (ValueError, OSError):
            raise TaskFailure("context", "Constitution or task context unavailable.") from None
        # Preparation is complete. The transaction must commit before any entry
        # into Harness.run; a crash after reservation never refunds this attempt.
        with state.write_transaction():
            current = read_config(home)
            timeout = bound_timeout(current, config.get("harness"), config.get("browser"))
            allowed = state.reserve_attempt(job["id"], load_policy(current))
        if not allowed:
            return False
        result = harness.run(prompt, home / "workspaces", timeout, lock_fd=lock_fd, home=home)
    except KeyboardInterrupt:
        state.finish(job["id"], "interrupted", error="Stopped by operator", error_code="interrupted")
        raise
    except Exception as exc:
        if isinstance(exc, TaskFailure):
            failure = exc
        elif isinstance(exc, (OSError, sqlite3.Error)):
            failure = TaskFailure("local_io", "Local harness I/O failed.")
        else:
            failure = TaskFailure("unknown", "Unexpected task execution failure.")
        state.finish(job["id"], "failed", error=failure.message, error_code=failure.code)
        raise failure from None
    state.finish(job["id"], "succeeded", result=result)
    return True
