"""Codex Edition. Model, authentication and native tools belong to Codex."""

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from ..core._task_files import task_directory
from ..core import isolation
from ..core.browser import MCP_SERVER_NAME, Browser, session_slot
from ..core.errors import PageUnavailable, TaskFailure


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
    retry_after = None
    if (size <= 8192 or len(lines) > 1) and re.match(r"^error:\s+", last, re.I):
        for category, pattern in (
            ("quota", r"\b(insufficient_quota|quota exceeded|usage limit|exceeded your current quota|billing hard limit)\b"),
            ("rate_limit", r"\b(rate_limit_exceeded|rate limit|rate_limit_error|too many requests|status 429|http 429)\b"),
            ("auth", r"\b(unauthorized|invalid_api_key|invalid api key|not logged in|status 401)\b"),
            ("network", r"\b(connection refused|failed to connect|dns error|network is unreachable)\b"),
        ):
            if re.search(pattern, last, re.I):
                code = category
                break
        if code in ("quota", "rate_limit"):
            found = re.search(r"(?:retry[-_ ]?after|retry in|reset after)[^0-9]{0,12}([0-9]{1,6})", last, re.I)
            if found:
                retry_after = max(1, min(86400, int(found.group(1))))
    return TaskFailure(code, f"Codex exited with code {returncode}.", retry_after=retry_after)


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _candidate_overrides(candidate) -> list[tuple[str, str]]:
    """Per-call Codex model/provider overrides; only references, never secrets."""
    if candidate is None or getattr(candidate, "legacy", True):
        return []
    provider = candidate.provider_config
    prefix = f"model_providers.{candidate.provider}"
    return [
        ("model", _toml_string(candidate.model)),
        ("model_provider", _toml_string(candidate.provider)),
        (f"{prefix}.name", _toml_string(candidate.provider)),
        (f"{prefix}.base_url", _toml_string(provider.base_url)),
        (f"{prefix}.env_key", _toml_string(candidate.credential)),
        (f"{prefix}.wire_api", _toml_string(provider.wire_api)),
    ]


def _restricted_env(profile: Path, overrides: dict[str, str]) -> dict[str, str]:
    credential = next((json.loads(v) for k, v in overrides.items() if k.endswith(".env_key")), None)
    if credential is None:
        # Native login and endpoint selection must stay paired. Reject a polluted
        # native configuration at preflight instead of using a fallback endpoint.
        return os.environ.copy()
    allowed = {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "SSL_CERT_FILE",
               "SSL_CERT_DIR", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
               "http_proxy", "https_proxy", "all_proxy", "no_proxy", credential}
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    env.update(HOME=str(profile), CODEX_HOME=str(profile))
    return env


def _check_mcp(executable: str, flags: list[str], config: dict[str, str],
               cwd: Path, env: dict[str, str], timeout: float):
    """Check Codex's merged configuration, including system and project layers."""
    prefix = f"mcp_servers.{MCP_SERVER_NAME}"
    try:
        result = subprocess.run([executable, "mcp", "list", "--json", *flags],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, cwd=cwd, env=env,
                                check=True, timeout=min(5, timeout))
        servers = json.loads(result.stdout)
        expected = {"type": "stdio", "command": sys.executable,
                    "args": json.loads(config[f"{prefix}.args"]),
                    "env": None, "env_vars": [], "cwd": None}
        if (isinstance(servers, list) and len(servers) == 1
                and servers[0]["name"] == MCP_SERVER_NAME and servers[0]["enabled"] is True
                and servers[0]["transport"] == expected and config[f"{prefix}.required"] == "true"):
            return
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        pass
    raise TaskFailure("browser_preflight", "Cannot verify the restricted MCP configuration.")



class Codex:
    def __init__(self, executable: str, browser: Browser | None = None,
                 isolation_config: isolation.IsolationConfig | None = None):
        self.executable = executable
        self.browser = browser or Browser()
        self.isolation = isolation_config or isolation.IsolationConfig()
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
        if self.isolation.enabled:
            # Fail closed: an enabled isolation configuration with a missing
            # launcher must not silently fall back to the worker's identity.
            isolation.preflight(self.isolation, step=False, model=True)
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
        if self.browser.restricted:
            # Restricted mode checks the browser only when a browsing task is
            # claimed, so a broken browser runtime cannot block ordinary chat.
            return message
        browser = self.browser.check()
        return f"{message}\n{browser}" if browser else message

    def check_browser(self) -> str:
        """Per-task preflight for restricted browser tasks."""
        return self.browser.check()

    def run(self, prompt: str, workspace: Path, timeout: int, *,
            lock_fd: int, home: Path, browser_task: dict | None = None,
            candidate=None) -> str:
        model_overrides = _candidate_overrides(candidate)
        if browser_task:
            if not self.browser.restricted:
                raise TaskFailure("browser_unavailable",
                                  "Restricted browser mode is not configured.")
            # The worker already holds a browser session slot around this call.
            return self._run_restricted(prompt, workspace, timeout, lock_fd=lock_fd,
                                        home=home, browser_task=browser_task,
                                        model_overrides=model_overrides)
        if self.browser.enabled and not self.browser.restricted:
            with session_slot(home, self.browser.config.max_concurrent_sessions):
                return self._run(prompt, workspace, timeout, lock_fd=lock_fd, home=home,
                                 model_overrides=model_overrides)
        return self._run(prompt, workspace, timeout, lock_fd=lock_fd, home=home,
                         model_overrides=model_overrides)

    def _run(self, prompt: str, workspace: Path, timeout: int, *,
             lock_fd: int, home: Path, model_overrides=()) -> str:
        if self.isolation.enabled:
            with isolation.model_scratch_dir(self.isolation) as tmp:
                return self._invoke(prompt, workspace, timeout, tmp, list(model_overrides),
                                    lock_fd=lock_fd, home=home, isolated=True)
        with task_directory(home, lock_fd) as tmp:
            overrides = list(model_overrides) + self.browser.codex_overrides(tmp)
            return self._invoke(prompt, workspace, timeout, tmp, overrides,
                                lock_fd=lock_fd, home=home)

    def _run_restricted(self, prompt: str, workspace: Path, timeout: int, *,
                        lock_fd: int, home: Path, browser_task: dict,
                        model_overrides=()) -> str:
        if browser_task.get("mode") == "public_web" or self.browser.config.mode == "public_web":
            return self._run_web(prompt, workspace, timeout, lock_fd=lock_fd, home=home,
                                 browser_task=browser_task, model_overrides=model_overrides)
        from ..core.browser_reader import ReaderSession

        session = ReaderSession(browser_task["url"], self.browser.config, timeout)
        # Bind the trusted record to this single invocation so a record from an
        # earlier task can never be replayed as evidence for this one.
        browser_task["record_token"] = session.token
        with task_directory(home, lock_fd, isolated=True) as tmp:
            socket_path = session.attach(tmp)
            try:
                overrides = list(model_overrides) + self.browser.restricted_overrides(socket_path)
                try:
                    reply = self._invoke(prompt, workspace, timeout, tmp, overrides,
                                         lock_fd=lock_fd, home=home, restricted=True)
                finally:
                    session.close()
            finally:
                outcome = session.result
        if outcome is None:
            # The model answered but never asked for the page: not a read.
            raise TaskFailure("browser_no_read", "The model did not read the bound page.")
        if not outcome.get("ok"):
            if outcome.get("error") == "browser_runtime":
                raise TaskFailure("browser_runtime", "The browser runtime exited before reading the page.")
            raise PageUnavailable(outcome.get("error", "browser_unavailable"))
        # Only a credential produced by the worker-side reader counts as a read;
        # a model reply alone is never evidence that the page was opened.
        browser_task["record"] = outcome
        return reply

    def _run_web(self, prompt: str, workspace: Path, timeout: int, *,
                 lock_fd: int, home: Path, browser_task: dict, model_overrides=()) -> str:
        from ..core.web_reader import WebSession

        session = WebSession(browser_task, self.browser.config, timeout)
        browser_task["record_token"] = session.token
        with task_directory(home, lock_fd, isolated=True) as tmp:
            socket_path = session.attach(tmp)
            try:
                overrides = list(model_overrides) + self.browser.web_overrides(socket_path)
                try:
                    reply = self._invoke(prompt, workspace, timeout, tmp, overrides,
                                         lock_fd=lock_fd, home=home, restricted=True)
                finally:
                    session.close()
                    browser_task["progress"] = session.snapshot_progress()
            finally:
                outcome = session.result()
        if outcome is None:
            raise TaskFailure("browser_no_read", "The model did not open any public page.")
        if not outcome.get("ok"):
            code = outcome.get("error", "browser_no_read")
            if code in ("browser_runtime",):
                raise TaskFailure("browser_runtime", "The browser runtime exited before finishing.")
            if code in ("browser_no_read",):
                raise TaskFailure("browser_no_read", "The model answered without opening a public page.")
            raise PageUnavailable(code)
        browser_task["record"] = outcome
        return reply

    def _invoke(self, prompt: str, workspace: Path, timeout: int, tmp: Path,
                overrides: list[tuple[str, str]], *, lock_fd: int, home: Path,
                restricted: bool = False, isolated: bool = False) -> str:
        output = tmp / "reply.txt"
        command = [
            self.executable, "exec", "--ephemeral", "--sandbox", "read-only",
            "--skip-git-repo-check",
        ]
        flags = [arg for key, value in overrides for arg in ("-c", f"{key}={value}")]
        env = None
        cwd = workspace
        if isolated:
            # The model role runs through its launcher with a clean environment
            # and writes the reply into the scratch directory. The worker never
            # passes its own environment or identity to the model process.
            if not isolation.launcher_ready(self.isolation.model_launcher):
                raise TaskFailure("isolation_unavailable",
                                  "Isolation model launcher is unavailable.")
            command = [*self.isolation.model_launcher, *command]
            cwd = tmp
        else:
            output.touch(mode=0o600)
        if restricted:
            deadline = time.monotonic() + timeout
            workspace = tmp / "profile"
            config = dict(overrides)
            env = _restricted_env(workspace, config)
            _check_mcp(self.executable, flags, config, workspace, env, timeout)
            timeout = max(0, deadline - time.monotonic())
        command.extend(flags)
        command.extend(["--output-last-message", str(output), "-"])
        with tempfile.TemporaryFile() as stderr, _parent_watch() as watch, subprocess.Popen(
            [sys.executable, str(Path(__file__).with_name("_wait.py")),
             str(lock_fd), str(watch), str(home), tmp.name, *command],
            cwd=cwd, env=env, start_new_session=True, pass_fds=(lock_fd, watch),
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
