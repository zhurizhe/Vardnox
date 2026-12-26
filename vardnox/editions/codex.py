"""Codex Edition. Model, authentication and native tools belong to Codex."""

import os
import re
import signal
import subprocess
import sys
import tempfile
from contextlib import contextmanager, suppress
from pathlib import Path

from ..core._task_files import task_directory
from ..core.browser import Browser, session_slot
from ..core.errors import TaskFailure


@contextmanager
def _parent_watch():
    # EOF survives abrupt worker death, without PID reuse or polling races.
    read_fd, write_fd = os.pipe()
    try:
        yield read_fd
    finally:
        os.close(read_fd)
        os.close(write_fd)


def _exit_failure(returncode: int, stderr) -> TaskFailure:
    if returncode < 0:
        return TaskFailure("process_exit", f"Codex terminated by signal {-returncode}.")
    # The CLI can echo the prompt. Only inspect a complete terminal error line.
    size = stderr.seek(0, os.SEEK_END)
    stderr.seek(max(0, size - 8192))
    lines = stderr.read(8192).rstrip().splitlines()
    last = lines[-1].decode("utf-8", errors="replace") if lines else ""
    code = "process_exit"
    if (size <= 8192 or len(lines) > 1) and re.match(r"^error:\s+", last, re.I):
        for category, pattern in (
            ("quota", r"\b(insufficient_quota|quota exceeded|usage limit|exceeded your current quota)\b"),
            ("rate_limit", r"\b(rate_limit_exceeded|rate limit|status 429)\b"),
            ("auth", r"\b(unauthorized|invalid_api_key|invalid api key|not logged in|status 401)\b"),
            ("network", r"\b(connection refused|failed to connect|dns error|network is unreachable)\b"),
        ):
            if re.search(pattern, last, re.I):
                code = category
                break
    return TaskFailure(code, f"Codex exited with code {returncode}.")


class Codex:
    def __init__(self, executable: str, browser: Browser | None = None):
        self.executable = executable
        self.browser = browser or Browser()
        self._checked = None

    def _probe(self, *args: str) -> str:
        with subprocess.Popen(
            [self.executable, *args], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
        ) as process:
            try:
                output, _ = process.communicate(timeout=5)
            except BaseException as exc:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                if isinstance(exc, subprocess.TimeoutExpired):
                    raise RuntimeError(f"Codex {' '.join(args)} check timed out") from None
                raise
            if process.returncode:
                raise RuntimeError(f"Codex {' '.join(args)} check failed (exit {process.returncode})")
        return output.decode("utf-8", errors="replace")

    def check(self) -> str:
        # Idle checks only inspect the pinned file. Never submit a prompt here.
        info = os.stat(self.executable)
        stamp = (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size)
        if not os.access(self.executable, os.X_OK):
            raise RuntimeError(f"Not executable: {self.executable}")
        if self._checked is None:
            version = re.search(r"(?m)^codex-cli (\S+)", self._probe("--version"))
            if not version:
                raise RuntimeError("Expected codex-cli in --version output")
            help_text = self._probe("exec", "--help")
            required = ["--ephemeral", "--sandbox", "--skip-git-repo-check",
                        "--output-last-message"]
            if self.browser.enabled:
                required.append("--config")
            for flag in required:
                if flag not in help_text:
                    raise RuntimeError(f"Codex exec help is missing {flag}")
            self._checked = (stamp, version.group(1))
        if self._checked[0] != stamp:
            raise RuntimeError("Codex executable changed. Restart the worker.")
        message = f"codex-cli {self._checked[1]} at {self.executable} (local CLI check only)"
        browser = self.browser.check()
        return f"{message}\n{browser}" if browser else message

    def run(self, prompt: str, workspace: Path, timeout: int, *,
            lock_fd: int, home: Path) -> str:
        if self.browser.enabled:
            with session_slot(home, self.browser.config.max_concurrent_sessions):
                return self._run(prompt, workspace, timeout, lock_fd=lock_fd, home=home)
        return self._run(prompt, workspace, timeout, lock_fd=lock_fd, home=home)

    def _run(self, prompt: str, workspace: Path, timeout: int, *,
             lock_fd: int, home: Path) -> str:
        with task_directory(home, lock_fd) as tmp:
            output = tmp / "reply.txt"
            output.touch(mode=0o600)
            command = [
                self.executable, "exec", "--ephemeral", "--sandbox", "read-only",
                "--skip-git-repo-check",
            ]
            for key, value in self.browser.codex_overrides(tmp):
                command.extend(["-c", f"{key}={value}"])
            command.extend(["--output-last-message", str(output), "-"])
            with tempfile.TemporaryFile() as stderr, _parent_watch() as watch, subprocess.Popen(
                [sys.executable, str(Path(__file__).with_name("_wait.py")),
                 str(lock_fd), str(watch), str(home), tmp.name, *command],
                cwd=workspace, start_new_session=True, pass_fds=(lock_fd, watch),
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=stderr,
            ) as process:
                try:
                    process.communicate(prompt.encode("utf-8"), timeout=timeout)
                except BaseException as exc:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    if isinstance(exc, subprocess.TimeoutExpired):
                        raise TaskFailure("timeout", f"Codex timed out after {timeout}s.") from None
                    raise
                if process.returncode:
                    raise _exit_failure(process.returncode, stderr)
            try:
                reply = output.read_text(encoding="utf-8").strip() if output.is_file() else ""
            except UnicodeDecodeError:
                raise TaskFailure("invalid_reply", "Invalid Codex reply encoding.") from None
            if not reply:
                raise TaskFailure("no_reply", "Codex returned no final message.")
            return reply
