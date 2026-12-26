"""Browser capability: [browser] policy, local preflight and session limits.

Vardnox attaches a Playwright MCP server to harness invocations when browser
access is enabled. The harness model operates the browser; Vardnox owns the
configuration, the injected MCP settings and the session concurrency cap.
"""

import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from .errors import TaskFailure

MCP_SERVER_NAME = "vardnox_browser"
MANAGED_FLAGS = ("--headless", "--isolated", "--timeout-navigation", "--idle-timeout")
_ALLOWED_KEYS = {
    "enabled", "headless", "max_concurrent_sessions", "navigation_timeout_seconds",
    "idle_timeout_seconds", "command", "args", "env",
}
_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PROBE_TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class BrowserConfig:
    enabled: bool = False
    headless: bool = True
    max_concurrent_sessions: int = 1
    navigation_timeout_seconds: int = 30
    idle_timeout_seconds: int = 300
    command: str | None = None
    args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()


def _boolean(spec: dict, key: str, default: bool) -> bool:
    value = spec.get(key, default)
    if type(value) is not bool:
        raise ValueError(f"browser.{key} must be true or false")
    return value


def _integer(spec: dict, key: str, default: int, low: int, high: int) -> int:
    value = spec.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"browser.{key} must be an integer from {low} to {high}")
    return value


def load_browser_config(config: dict) -> BrowserConfig:
    spec = config.get("browser", {})
    if not isinstance(spec, dict):
        raise ValueError("Expected [browser] table in config.toml")
    unknown = spec.keys() - _ALLOWED_KEYS
    if unknown:
        raise ValueError(f"Unsupported [browser] keys: {', '.join(sorted(unknown))}")
    enabled = _boolean(spec, "enabled", False)
    headless = _boolean(spec, "headless", True)
    max_sessions = _integer(spec, "max_concurrent_sessions", 1, 1, 16)
    navigation = _integer(spec, "navigation_timeout_seconds", 30, 1, 3600)
    idle = _integer(spec, "idle_timeout_seconds", 300, 0, 86400)

    raw_args = spec.get("args", [])
    if not isinstance(raw_args, list) or any(not isinstance(item, str) for item in raw_args):
        raise ValueError("browser.args must be an array of strings")
    for item in raw_args:
        if "\x00" in item:
            raise ValueError("browser.args must not contain NUL bytes")
        flag = item.split("=", 1)[0]
        if flag in MANAGED_FLAGS:
            raise ValueError(f"browser.args must not set {flag}; use [browser] settings")

    raw_env = spec.get("env", {})
    if not isinstance(raw_env, dict):
        raise ValueError("browser.env must be a table of strings")
    for key, value in raw_env.items():
        if not isinstance(key, str) or not _ENV_KEY.fullmatch(key):
            raise ValueError("browser.env keys must be environment variable names")
        if not isinstance(value, str) or "\x00" in value:
            raise ValueError(f"browser.env.{key} must be a string without NUL bytes")

    command = spec.get("command")
    if command is not None:
        if not isinstance(command, str) or not command.strip():
            raise ValueError("browser.command must be a nonempty string")
        command = command.strip()
        if "/" in command and not os.path.isabs(command):
            raise ValueError("Use an absolute path or a command on PATH for browser.command")
    if enabled:
        if command is None:
            raise ValueError("browser.command is required when browser.enabled is true")
        found = shutil.which(command)
        if not found or not os.path.isfile(found):
            raise ValueError(f"Browser command missing or not executable: {command}")
        command = os.path.abspath(found)
    return BrowserConfig(
        enabled=enabled,
        headless=headless,
        max_concurrent_sessions=max_sessions,
        navigation_timeout_seconds=navigation,
        idle_timeout_seconds=idle,
        command=command,
        args=tuple(raw_args),
        env=tuple(sorted(raw_env.items())),
    )


def _toml_string(value: str) -> str:
    # TOML basic strings accept the JSON escapes used for paths and flags.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


class Browser:
    """Validated settings plus local runtime preflight state."""

    def __init__(self, config: BrowserConfig | None = None):
        self.config = config or BrowserConfig()
        self._checked = None

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    def _stamp(self) -> tuple:
        paths = [self.config.command]
        for item in self.config.args:
            if os.path.isabs(item) and os.path.isfile(item):
                paths.append(item)
        stamp = []
        for path in paths:
            info = os.stat(path)
            stamp.append((path, info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size))
        return tuple(stamp)

    def _probe(self, flag: str) -> str:
        env = dict(os.environ)
        env.update(dict(self.config.env))
        with subprocess.Popen(
            [self.config.command, *self.config.args, flag], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True, env=env,
        ) as process:
            try:
                output, _ = process.communicate(timeout=_PROBE_TIMEOUT_SECONDS)
            except BaseException as exc:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                if isinstance(exc, subprocess.TimeoutExpired):
                    raise RuntimeError(f"Browser MCP {flag} check timed out") from None
                raise
            if process.returncode:
                raise RuntimeError(f"Browser MCP {flag} check failed (exit {process.returncode})")
        return output.decode("utf-8", errors="replace")

    def check(self) -> str:
        if not self.config.enabled:
            return ""
        try:
            stamp = self._stamp()
        except OSError:
            raise RuntimeError(f"Browser command missing: {self.config.command}") from None
        if not os.access(self.config.command, os.X_OK):
            raise RuntimeError(f"Not executable: {self.config.command}")
        if self._checked is None:
            output = self._probe("--version")
            version = next((line.strip() for line in output.splitlines() if line.strip()), "")
            if not version:
                raise RuntimeError("Browser MCP returned no version")
            help_text = self._probe("--help")
            for flag in MANAGED_FLAGS:
                if flag not in help_text:
                    raise RuntimeError(f"Browser MCP help is missing {flag}")
            self._checked = (stamp, version[:120])
        elif self._checked[0] != stamp:
            raise RuntimeError("Browser runtime changed. Restart the worker.")
        return f"browser: {self._checked[1]} at {self.config.command} (local check only)"

    def codex_overrides(self, task_dir: Path) -> list[tuple[str, str]]:
        """Build MCP overrides using the private directory owned by this run."""
        cfg = self.config
        if not cfg.enabled:
            return []
        command = cfg.command
        args = list(cfg.args)
        if cfg.headless:
            args.append("--headless")
        args.extend([
            "--isolated",
            "--timeout-navigation", str(cfg.navigation_timeout_seconds * 1000),
            "--idle-timeout", str(cfg.idle_timeout_seconds * 1000),
        ])
        if cfg.env:
            # Only the MCP launcher applies these values. Keep the snapshot
            # available for lazy starts and reconnects until the task ends.
            snapshot_path = task_dir / "browser-env.json"
            fd = os.open(snapshot_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as snapshot:
                json.dump(dict(cfg.env), snapshot)
            launcher = Path(__file__).with_name("_browser_exec.py")
            args = ["-I", "-S", str(launcher), str(snapshot_path), command, *args]
            command = sys.executable
        prefix = f"mcp_servers.{MCP_SERVER_NAME}"
        return [
            (f"{prefix}.enabled", "true"),
            (f"{prefix}.command", _toml_string(command)),
            (f"{prefix}.args", "[" + ", ".join(_toml_string(item) for item in args) + "]"),
            (f"{prefix}.startup_timeout_sec", "30"),
            (f"{prefix}.tool_timeout_sec", str(max(120, cfg.navigation_timeout_seconds * 2))),
            (f"{prefix}.default_tools_approval_mode", _toml_string("approve")),
        ]


@contextmanager
def session_slot(home: Path, limit: int):
    """Hold one of `limit` non-blocking browser session slots for a task run."""
    directory = home / "runtime/browser/sessions"
    directory.mkdir(parents=True, exist_ok=True)
    for index in range(limit):
        handle = (directory / f"slot-{index}.lock").open("a")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            continue
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            handle.close()
        return
    raise TaskFailure("browser_busy", f"Browser session limit reached ({limit}).")
