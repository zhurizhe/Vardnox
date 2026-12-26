"""Run one claimed task. Never replay an uncertain or failed invocation."""

from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from .errors import TaskFailure
from .governance import compose
from .state import State


class Harness(Protocol):
    def check(self) -> str: ...
    def run(self, prompt: str, workspace: Path, timeout: int, *,
            lock_fd: int, home: Path) -> str: ...


HarnessLoader = Callable[[dict], Harness]


def execute(home: Path, state: State, harness: Harness, job, timeout: int, *, lock_fd: int) -> None:
    try:
        try:
            prompt = compose(home, job["task"])
        except (ValueError, OSError):
            raise TaskFailure("context", "Constitution or task context unavailable.") from None
        result = harness.run(prompt, home / "workspaces", timeout, lock_fd=lock_fd, home=home)
    except KeyboardInterrupt:
        state.finish(job["id"], "interrupted", error="Stopped by operator", error_code="interrupted")
        raise
    except Exception as exc:
        if isinstance(exc, TaskFailure):
            failure = exc
        elif isinstance(exc, OSError):
            failure = TaskFailure("local_io", "Local harness I/O failed.")
        else:
            failure = TaskFailure("unknown", "Unexpected task execution failure.")
        state.finish(job["id"], "failed", error=failure.message, error_code=failure.code)
        raise failure from None
    state.finish(job["id"], "succeeded", result=result)
