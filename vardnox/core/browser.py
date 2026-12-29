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
from urllib.parse import urlsplit

from .errors import TaskFailure

MCP_SERVER_NAME = "vardnox_browser"
MANAGED_FLAGS = ("--headless", "--isolated", "--timeout-navigation", "--idle-timeout")
RESTRICTED_FLAGS = ("--no-webmcp", "--block-service-workers", "--output-dir")
# Options that would persist a profile, load cookies, skip TLS checks, expose
# local files or attach to another browser are refused in restricted mode.
FORBIDDEN_RESTRICTED_ARGS = (
    "--save-session", "--allow-unrestricted-file-access", "--ignore-https-errors",
    "--storage-state", "--secrets", "--cdp-endpoint", "--extension", "--init-page",
    "--init-script", "--grant-permissions", "--user-data-dir", "--config",
)
_ALLOWED_MODES = ("full", "slack_dm", "public_web")
_ALLOWED_KEYS = {
    "enabled", "headless", "max_concurrent_sessions", "navigation_timeout_seconds",
    "idle_timeout_seconds", "command", "args", "env", "mode", "allowed_origins",
    "search_url", "max_sites", "max_pages", "max_actions",
}
_DEFAULT_SEARCH_URL = "https://html.duckduckgo.com/html/?q={query}"
_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# In restricted mode [browser.env] may only carry non-credential settings that
# the browser runtime legitimately needs. Secrets, proxy variables and loader
# hooks must come from the isolated deployment, never from this config table.
RESTRICTED_ENV_KEYS = frozenset({
    "HOME", "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR",
    "LD_LIBRARY_PATH", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
})
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*")
_PROBE_TIMEOUT_SECONDS = 10
_MAX_URL_LENGTH = 2048


class PageUrlError(ValueError):
    """A fixed, safe reason code for a rejected page address."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _split_authority(authority: str):
    if "@" in authority or "\\" in authority:
        raise PageUrlError("credentials_not_allowed")
    if authority.startswith("["):
        raise PageUrlError("invalid_url")
    host, sep, port_text = authority.partition(":")
    host = host.lower()
    if not host or not _HOST.fullmatch(host) or len(host) > 253:
        raise PageUrlError("invalid_url")
    labels = host.split(".")
    if len(labels) < 2 or all(label.isdigit() for label in labels):
        # Single-label hosts (localhost, intranet names) and IP literals are
        # never approved page origins; the allowlist is DNS-only by design.
        raise PageUrlError("invalid_url")
    if sep:
        if not port_text.isdigit() or not port_text.isascii():
            raise PageUrlError("port_not_allowed")
        if int(port_text) != 443:
            raise PageUrlError("port_not_allowed")
    return host, None


def normalize_origin(raw: object) -> str:
    """Validate an https://host origin with nothing else attached."""
    if not isinstance(raw, str) or not raw or len(raw) > _MAX_URL_LENGTH:
        raise PageUrlError("invalid_url")
    if any(ch in raw for ch in "\r\n\t\x00 \\?#") or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise PageUrlError("invalid_url")
    scheme, sep, rest = raw.partition("://")
    if not sep or scheme.lower() != "https":
        raise PageUrlError("https_required")
    if not rest or "/" in rest:
        raise PageUrlError("invalid_url")
    host, _ = _split_authority(rest)
    return f"https://{host}"


def normalize_page_url(raw: object) -> tuple[str, str]:
    """Return (canonical URL, origin). Only plain, unqueried HTTPS pages pass."""
    if not isinstance(raw, str) or not raw or len(raw) > _MAX_URL_LENGTH:
        raise PageUrlError("invalid_url")
    if raw != raw.strip() or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in raw):
        raise PageUrlError("invalid_url")
    if "\\" in raw:
        raise PageUrlError("invalid_url")
    scheme, sep, rest = raw.partition("://")
    if not sep or scheme.lower() != "https":
        raise PageUrlError("https_required")
    if "?" in rest:
        raise PageUrlError("query_not_allowed")
    if "#" in rest:
        raise PageUrlError("fragment_not_allowed")
    authority, slash, path = rest.partition("/")
    host, port = _split_authority(authority)
    origin = f"https://{host}" + (f":{port}" if port else "")
    canonical_path = "/" + path if slash else "/"
    return origin + canonical_path, origin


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
    mode: str = "full"
    allowed_origins: tuple[str, ...] = ()
    search_url: str = _DEFAULT_SEARCH_URL
    max_sites: int = 6
    max_pages: int = 12
    max_actions: int = 30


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

    mode = spec.get("mode", "full")
    if mode not in _ALLOWED_MODES:
        raise ValueError("browser.mode must be 'full', 'slack_dm' or 'public_web'")
    raw_origins = spec.get("allowed_origins", [])
    if not isinstance(raw_origins, list):
        raise ValueError("browser.allowed_origins must be a list of https origins")
    origins = []
    for item in raw_origins:
        try:
            origin = normalize_origin(item)
        except PageUrlError:
            raise ValueError("browser.allowed_origins must contain only https://host[:port] origins") from None
        if origin in origins:
            raise ValueError("browser.allowed_origins must not contain duplicates")
        origins.append(origin)
    if mode != "slack_dm" and raw_origins:
        raise ValueError("browser.allowed_origins requires browser.mode = \"slack_dm\"")
    if mode == "slack_dm":
        if not enabled:
            raise ValueError("browser.mode = \"slack_dm\" requires browser.enabled = true")
        if not headless:
            raise ValueError("browser.mode = \"slack_dm\" requires browser.headless = true")
        if not origins:
            raise ValueError("browser.mode = \"slack_dm\" requires at least one allowed origin")
    search_url = spec.get("search_url", _DEFAULT_SEARCH_URL)
    if not isinstance(search_url, str) or "{query}" not in search_url:
        raise ValueError("browser.search_url must contain {query}")
    if len(search_url) > 2048 or any(ch in search_url for ch in "\r\n\t\x00 \\"):
        raise ValueError("browser.search_url is invalid")
    parsed_search = urlsplit(search_url.replace("{query}", "test"))
    if parsed_search.scheme != "https" or not parsed_search.hostname or parsed_search.username or parsed_search.password:
        raise ValueError("browser.search_url must be an https URL without credentials")
    if mode == "public_web":
        if not enabled:
            raise ValueError("browser.mode = \"public_web\" requires browser.enabled = true")
        if not headless:
            raise ValueError("browser.mode = \"public_web\" requires browser.headless = true")
    max_sites = _integer(spec, "max_sites", 6, 1, 50)
    max_pages = _integer(spec, "max_pages", 12, 1, 100)
    max_actions = _integer(spec, "max_actions", 30, 1, 200)

    raw_args = spec.get("args", [])
    if not isinstance(raw_args, list) or any(not isinstance(item, str) for item in raw_args):
        raise ValueError("browser.args must be an array of strings")
    for item in raw_args:
        if "\x00" in item:
            raise ValueError("browser.args must not contain NUL bytes")
        flag = item.split("=", 1)[0]
        if flag in MANAGED_FLAGS:
            raise ValueError(f"browser.args must not set {flag}; use [browser] settings")
        if mode in ("slack_dm", "public_web") and (flag in RESTRICTED_FLAGS or flag in FORBIDDEN_RESTRICTED_ARGS):
            raise ValueError(f"browser.args must not set {flag} in {mode} mode")

    raw_env = spec.get("env", {})
    if not isinstance(raw_env, dict):
        raise ValueError("browser.env must be a table of strings")
    for key, value in raw_env.items():
        if not isinstance(key, str) or not _ENV_KEY.fullmatch(key):
            raise ValueError("browser.env keys must be environment variable names")
        if mode in ("slack_dm", "public_web") and key not in RESTRICTED_ENV_KEYS:
            raise ValueError(f"browser.env.{key} is not allowed in {mode} mode")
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
        if mode in ("slack_dm", "public_web"):
            # Runtime availability is checked after a browsing task is claimed
            # and before it is charged, so a missing runtime cannot block
            # ordinary chat or reinterpret a request as chat at ingress.
            found = shutil.which(command)
            if found and os.path.isfile(found):
                command = os.path.abspath(found)
        else:
            found = shutil.which(command)
            if not found or not os.path.isfile(found):
                raise ValueError(f"Browser command missing or not executable: {command}")
            command = os.path.abspath(found)
    slack_spec = config.get("slack")
    slack_on = isinstance(slack_spec, dict) and slack_spec.get("enabled") is True
    if enabled and slack_on and mode not in ("slack_dm", "public_web"):
        # Slack and a full-permission browser together would hand every DM the
        # entire browser toolset. Require the explicit restricted mode instead.
        raise ValueError("browser.mode = \"full\" cannot be combined with slack.enabled = true; "
                         "use browser.mode = \"slack_dm\" with allowed_origins")
    return BrowserConfig(
        enabled=enabled,
        headless=headless,
        max_concurrent_sessions=max_sessions,
        navigation_timeout_seconds=navigation,
        idle_timeout_seconds=idle,
        command=command,
        args=tuple(raw_args),
        env=tuple(sorted(raw_env.items())),
        mode=mode,
        allowed_origins=tuple(origins),
        search_url=search_url,
        max_sites=max_sites,
        max_pages=max_pages,
        max_actions=max_actions,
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

    @property
    def restricted(self) -> bool:
        return self.config.mode in ("slack_dm", "public_web")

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
        if self.restricted:
            # Preflight must not see Slack tokens or model keys either.
            from .browser_reader import browser_environment
            env = browser_environment(self.config)
        else:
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
        if self.restricted:
            # Restricted mode has its own preflight, run only for browsing
            # tasks; ordinary chat must not depend on the browser runtime.
            from .browser_reader import check_reader
            check_reader(self)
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
            required = MANAGED_FLAGS + (RESTRICTED_FLAGS + ("--allowed-origins",) if self.restricted else ())
            for flag in required:
                if flag not in help_text:
                    raise RuntimeError(f"Browser MCP help is missing {flag}")
            self._checked = (stamp, version[:120])
        elif self._checked[0] != stamp:
            raise RuntimeError("Browser runtime changed. Restart the worker.")
        return f"browser: {self._checked[1]} at {self.config.command} (local check only)"

    def codex_overrides(self, task_dir: Path) -> list[tuple[str, str]]:
        """Build standard MCP overrides using the private directory owned by this run."""
        cfg = self.config
        if not cfg.enabled or cfg.mode != "full":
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

    def restricted_overrides(self, socket_path: str) -> list[tuple[str, str]]:
        """Bounded read_page tool; the MCP server only relays to the worker socket."""
        cfg = self.config
        if not cfg.enabled or cfg.mode != "slack_dm":
            return []
        return self._reader_overrides(socket_path, "browser_reader.py", ["read_page"])

    def web_overrides(self, socket_path: str) -> list[tuple[str, str]]:
        if not self.enabled or self.config.mode != "public_web":
            return []
        return self._reader_overrides(socket_path, "web_reader.py",
                                      ["search_web", "open_page", "web_action"])

    def _reader_overrides(self, socket_path: str, script: str, tools: list[str]):
        cfg = self.config
        prefix = f"mcp_servers.{MCP_SERVER_NAME}"
        args = ["-I", str(Path(__file__).with_name(script)), "serve", socket_path]
        return [
            (f"{prefix}.enabled", "true"),
            (f"{prefix}.command", _toml_string(sys.executable)),
            (f"{prefix}.args", "[" + ", ".join(_toml_string(item) for item in args) + "]"),
            (f"{prefix}.startup_timeout_sec", "30"),
            (f"{prefix}.tool_timeout_sec", str(max(120, cfg.navigation_timeout_seconds * 2))),
            (f"{prefix}.default_tools_approval_mode", _toml_string("approve")),
            (f"{prefix}.enabled_tools", json.dumps(tools)),
            (f"{prefix}.disabled_tools", "[]"),
            # An optional server can miss the first turn during cold startup.
            (f"{prefix}.required", "true"),
            (f"{prefix}.startup_readiness", '"connection"'),
            # Resource helpers are native Codex functions, outside enabled_tools.
            ("web_search", _toml_string("disabled")),
            ("features.shell_tool", "false"),
            ("features.unified_exec", "false"),
            ("features.view_image", "false"),
            ("features.goals", "false"),
            ("features.multi_agent", "false"),
            ("features.image_generation", "false"),
            ("features.apps", "false"),
            ("tools.experimental_request_user_input.enabled", "false"),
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
