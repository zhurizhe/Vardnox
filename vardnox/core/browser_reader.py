"""Restricted single-page reader used by Slack DM browsing tasks.

Two halves share this module:

* The worker starts a :class:`ReaderSession`. Its private unix socket is the
  only way to ask for a read, and it always navigates to the URL bound to the
  task in SQLite. The structured credential it produces stays in the worker.
* ``browser_reader.py serve <socket>`` is the stdio MCP server that Codex sees
  as ``vardnox_browser``. It exposes a single tool, ``read_page()``, which
  takes no arguments and forwards the call to the worker socket. The model can
  neither choose the URL nor fabricate the returned page text.

Playwright MCP runs as a child of the worker with a minimal environment built
from ``[browser.env]`` and a fixed allowlist, so Slack tokens and model keys
are never handed to Node or Chromium.
"""

import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

try:  # Imported as part of the package (worker side).
    from .browser import (
        RESTRICTED_ENV_KEYS, PageUrlError, normalize_origin, normalize_page_url,
    )
except ImportError:  # Launched directly by the MCP stdio server (python -I browser_reader.py).
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from vardnox.core.browser import (
        RESTRICTED_ENV_KEYS, PageUrlError, normalize_origin, normalize_page_url,
    )

MAX_CONTENT_CHARS = 12000
_DYNAMIC_WAIT_SECONDS = 5.0
_POLL_SECONDS = 0.5
_AUTH_PROTOCOL = "2025-06-18"
_SERVER_NAME = "vardnox_browser"

# Only these variables are inherited from the worker. Everything else
# (tokens, API keys, proxy credentials, and the worker's own HOME) is stripped
# before starting Playwright. The browser gets a dedicated HOME instead.
_BROWSER_ENV_ALLOWLIST = (
    "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR",
    "LD_LIBRARY_PATH", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
)
_DEFAULT_BROWSER_HOME = "/nonexistent"

_FAILURE_TEXT = {
    "page_unreachable": "无法连接该网页。",
    "access_denied": "站点拒绝访问该页面。",
    "not_found": "该页面不存在。",
    "login_required": "该页面需要登录后才能查看。",
    "empty_content": "页面没有可读正文。",
    "navigation_timeout": "页面加载超时。",
    "navigation_error": "浏览器加载页面失败。",
    "unsupported_redirect": "页面跳转到了未批准的来源。",
    "invalid_page": "页面内容无法安全读取。",
    "browser_unavailable": "浏览器暂不可用。",
}

_ERR_RE = re.compile(r"###\s*Error\s*\n+\s*Error:\s*(.*?)(?:\nCall log:.*)?\Z", re.S)
_RESULT_RE = re.compile(r"###\s*Result\s*\n(.*?)(?:\n###|\Z)", re.S)
_PAGE_URL_RE = re.compile(r"(?m)^- Page URL: (.*)$")
_PAGE_TITLE_RE = re.compile(r"(?m)^- Page Title: (.*)$")
# Real Playwright MCP prints e.g. "- HTTP status: 403 Forbidden".
_HTTP_STATUS_RE = re.compile(r"(?m)^- HTTP status: ([0-9]{3})\b")
_SNAPSHOT_RE = re.compile(r"### Snapshot r[0-9]+\n```yaml\n(.*?)\n```", re.S)


class ReaderUnavailable(Exception):
    """Page-level failure: reported as 'could not read', never filled in from memory."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class ReaderRuntimeError(Exception):
    """The browser runtime itself failed (for example the MCP process exited)."""

    def __init__(self, code: str = "browser_runtime"):
        self.code = code
        super().__init__(code)


def failure_message(code: str) -> str:
    """Chinese user-facing text for a fixed failure code."""
    return _FAILURE_TEXT.get(code, _FAILURE_TEXT["browser_unavailable"])


def browser_environment(config, *, home: str | None = None) -> dict[str, str]:
    env = {key: os.environ[key] for key in _BROWSER_ENV_ALLOWLIST if key in os.environ}
    # Re-filter explicit values too: callers may build BrowserConfig directly.
    env.update({key: value for key, value in dict(config.env).items()
                if key in RESTRICTED_ENV_KEYS})
    if home is not None:
        env["HOME"] = home
    env.setdefault("HOME", _DEFAULT_BROWSER_HOME)
    env.setdefault("PATH", "/usr/bin:/bin")
    return env


def mcp_arguments(config) -> list[str]:
    args = list(config.args)
    if config.headless:
        args.append("--headless")
    args.extend([
        "--isolated",
        "--timeout-navigation", str(config.navigation_timeout_seconds * 1000),
        "--idle-timeout", str(config.idle_timeout_seconds * 1000),
        "--no-webmcp",
        "--block-service-workers",
        "--allowed-origins", ";".join(config.allowed_origins),
    ])
    args.extend(["--output-dir", ""])
    return args


def _post(process, message: dict) -> None:
    try:
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()
    except (BrokenPipeError, OSError):
        raise ReaderRuntimeError("browser_runtime") from None


def _read_reply(process, request_id: int, deadline: float, cancel=None) -> dict:
    """Read replies on a helper thread so a hung MCP call hits our deadline.

    On timeout or cancellation the caller's finally block terminates the whole
    MCP process group, which closes the pipe and releases the helper thread.
    """
    box: dict = {}

    def pump() -> None:
        while True:
            line = process.stdout.readline()
            if not line:
                # The MCP process closed its output before answering this
                # request. That is a runtime failure, not a page-level error.
                box["runtime"] = "browser_runtime"
                return
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            if reply.get("id") == request_id:
                if "error" in reply:
                    box["error"] = "browser_unavailable"
                else:
                    box["result"] = reply.get("result") or {}
                return

    thread = threading.Thread(target=pump, name="vardnox-mcp-read", daemon=True)
    thread.start()
    while True:
        if cancel is not None and cancel.is_set():
            raise ReaderUnavailable("browser_unavailable")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ReaderUnavailable("navigation_timeout")
        thread.join(min(0.1, remaining))
        if not thread.is_alive():
            break
    if "runtime" in box:
        raise ReaderRuntimeError(box["runtime"])
    if "error" in box:
        raise ReaderUnavailable(box["error"])
    return box.get("result", {})


def _rpc(process, request_id, method: str, params: dict | None = None, *, deadline: float, cancel=None):
    message = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        message["id"] = request_id
    if params is not None:
        message["params"] = params
    if cancel is not None and cancel.is_set():
        raise ReaderUnavailable("browser_unavailable")
    _post(process, message)
    if request_id is None:
        return None
    return _read_reply(process, request_id, deadline, cancel=cancel)


def _tool_text(result: dict) -> str:
    parts = []
    for item in result.get("content", []) or []:
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
            parts.append(item["text"])
    return "\n".join(parts)


def _parse_error(text: str) -> str:
    match = _ERR_RE.search(text.strip())
    detail = (match.group(1) if match else text).strip().lower()
    if any(token in detail for token in ("err_name_not_resolved", "err_connection_refused",
                                         "err_internet_disconnected", "err_cert", "err_ssl",
                                         "err_address_unreachable")):
        return "page_unreachable"
    if "timeout" in detail or "timed out" in detail:
        return "navigation_timeout"
    if "err_aborted" in detail or "err_blocked_by" in detail or "err_access_denied" in detail:
        return "access_denied"
    return "navigation_error"


def _page_meta(text: str) -> tuple[str | None, str | None, int | None]:
    title = _PAGE_TITLE_RE.search(text)
    url = _PAGE_URL_RE.search(text)
    status = _HTTP_STATUS_RE.search(text)
    return (title.group(1).strip() if title else None,
            url.group(1).strip() if url else None,
            int(status.group(1)) if status else None)


def _clean_snapshot(snapshot: str) -> str:
    """Reduce the accessibility YAML to plain visible text without refs or URLs.

    Lines look like ``- paragraph [ref=e7]: text`` or
    ``- link "Learn more" [ref=e13] [cursor=pointer]:``. Property lines such as
    ``- /url: https://...`` carry targets, not visible text, and are dropped.
    """
    lines = []
    for raw in snapshot.splitlines():
        line = raw.strip()
        if not line.startswith("- "):
            continue
        content = re.sub(r"\s*\[[^\]]*\]", "", line[2:]).strip()
        if re.match(r"^/[a-z-]+:", content):
            continue
        if content.endswith(":"):
            text = content[:-1].strip().strip('"').strip()
            # Keep accessible names that are real words, drop bare roles.
            if not text or not re.search(r"[\w\u0080-\uffff]", text) or " " not in text and text.islower():
                continue
        elif ":" in content:
            text = content.split(":", 1)[1].strip()
        else:
            text = re.sub(r"^[a-z][a-z0-9_-]*\s+", "", content).strip()
        text = re.sub(r"\s+", " ", text).strip().strip('"').strip()
        if text:
            lines.append(text)
    return "\n".join(lines).strip()


_LOADING_MARKERS = (
    "still loading", "please wait", "loading...", "loading…", "content is loading",
    "正在加载", "加载中", "请稍候", "请稍等",
)


def _is_loading_placeholder(content: str) -> bool:
    """True for short pages that only show a loading placeholder."""
    probe = content.strip().lower()
    if not probe or len(probe) > 400:
        return False
    return any(marker in probe for marker in _LOADING_MARKERS)


def _is_login_wall(title: str, content: str) -> bool:
    """Detect obvious sign-in walls without rejecting ordinary pages that mention login."""
    if len(content) >= 2500:
        return False
    probe = (title + "\n" + content).lower()
    markers = ("sign in to continue", "log in to continue", "sign in to view",
               "登录后查看", "请先登录", "请登录后", "login required")
    return any(marker in probe for marker in markers)


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _terminate_group(process) -> None:
    """Terminate and reap the whole MCP process group, including Chromium."""
    try:
        process.stdin.close()
    except Exception:
        pass
    try:
        process.wait(timeout=0.2)
    except Exception:
        pass
    pgid = process.pid  # start_new_session=True makes the MCP its group leader.
    for sig, wait in ((signal.SIGTERM, 1.0), (signal.SIGKILL, 5.0)):
        if process.poll() is None or _group_alive(pgid):
            try:
                os.killpg(pgid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            process.wait(timeout=wait)
        except Exception:
            pass
        if not _group_alive(pgid):
            break
    if _group_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        deadline = time.monotonic() + 5.0
        while _group_alive(pgid) and time.monotonic() < deadline:
            time.sleep(0.05)
    try:
        process.stdout.close()
    except Exception:
        pass


class _ProcessGuard:
    """Idempotent owner of one MCP process group and its output directory."""

    def __init__(self, process):
        self.process = process
        self._lock = threading.Lock()
        self._stopped = False

    def terminate(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            _terminate_group(self.process)


class _ReadControl:
    """Per-thread hooks used by ReaderSession to abort and track its MCP child."""

    def __init__(self, cancel, on_start, on_stop, token=None):
        self.cancel = cancel
        self.on_start = on_start
        self.on_stop = on_stop
        self.token = token


_READ_CONTROL = threading.local()


def read_page(url: str, *, config, timeout: float) -> dict:
    """Navigate once to the bound URL and return a structured reading credential.

    Raises :class:`ReaderUnavailable` for page-level failures. The caller turns
    that into a cancelled task without saving any model answer. When the
    active :class:`ReaderSession` is closing, its cancel event aborts the wait
    and the MCP process group is terminated and reaped before returning.
    """
    control = getattr(_READ_CONTROL, "control", None)
    cancel = control.cancel if control is not None else None
    on_start = control.on_start if control is not None else None
    on_stop = control.on_stop if control is not None else None
    token = control.token if control is not None else None
    try:
        url, origin = normalize_page_url(url)
    except PageUrlError:
        raise ReaderUnavailable("invalid_page") from None
    if origin not in config.allowed_origins:
        raise ReaderUnavailable("invalid_page")
    budget = max(1.0, min(float(timeout), float(config.navigation_timeout_seconds) + _DYNAMIC_WAIT_SECONDS))
    deadline = time.monotonic() + budget
    env = browser_environment(config)
    guard = None
    try:
        with tempfile.TemporaryDirectory(prefix="vardnox-reader-") as output_dir:
            # Playwright MCP writes transient page snapshots here. The browser may
            # run as a different, unprivileged user, so allow create-only access
            # (sticky, no listing) while the worker keeps ownership for cleanup.
            os.chmod(output_dir, 0o1733)
            args = mcp_arguments(config)
            args[args.index("--output-dir") + 1] = output_dir
            try:
                process = subprocess.Popen(
                    [config.command, *args],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    env=env, start_new_session=True, text=True, bufsize=1,
                )
            except OSError:
                raise ReaderUnavailable("browser_unavailable") from None
            guard = _ProcessGuard(process)
            if on_start is not None:
                on_start(guard, output_dir)
            try:
                if cancel is not None and cancel.is_set():
                    raise ReaderUnavailable("browser_unavailable")
                _rpc(process, 1, "initialize", {
                    "protocolVersion": _AUTH_PROTOCOL, "capabilities": {},
                    "clientInfo": {"name": "vardnox-reader", "version": "1"},
                }, deadline=min(deadline, time.monotonic() + 20), cancel=cancel)
                _rpc(process, None, "notifications/initialized", {}, deadline=deadline, cancel=cancel)
                nav = _rpc(process, 2, "tools/call",
                           {"name": "browser_navigate", "arguments": {"url": url}},
                           deadline=deadline, cancel=cancel)
                nav_text = _tool_text(nav)
                if nav.get("isError"):
                    raise ReaderUnavailable(_parse_error(nav_text))
                _, nav_url, status = _page_meta(nav_text)
                if nav_url is None:
                    raise ReaderUnavailable("invalid_page")
                try:
                    nav_url, nav_origin = normalize_page_url(nav_url)
                except PageUrlError:
                    raise ReaderUnavailable("unsupported_redirect") from None
                if nav_origin != origin:
                    raise ReaderUnavailable("unsupported_redirect")
                if status is not None and status >= 400:
                    if status in (401, 403):
                        raise ReaderUnavailable("access_denied")
                    if status in (404, 410):
                        raise ReaderUnavailable("not_found")
                    raise ReaderUnavailable("navigation_error")
                title, final_url, content, truncated = _collect_body(
                    process, deadline, budget, origin, cancel=cancel)
                record = {
                    "ok": True,
                    "category": "read",
                    "url": final_url,
                    "origin": origin,
                    "title": title[:300],
                    "content": content,
                    "truncated": truncated or len(content) >= MAX_CONTENT_CHARS,
                    "read_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "http_status": status,
                }
                if token is not None:
                    record["token"] = token
                return record
            except (ReaderUnavailable, ReaderRuntimeError):
                raise
            except Exception:
                raise ReaderUnavailable("navigation_error") from None
            finally:
                guard.terminate()
    finally:
        # Called only after the process group is dead and the temporary
        # output directory has been removed.
        if on_stop is not None and guard is not None:
            on_stop(guard)


def _snapshot(process, request_id: int, deadline: float, origin: str, cancel=None
              ) -> tuple[str, str, int | None, str]:
    result = _rpc(process, request_id, "tools/call", {"name": "browser_snapshot", "arguments": {}},
                  deadline=deadline, cancel=cancel)
    text = _tool_text(result)
    if result.get("isError"):
        raise ReaderUnavailable(_parse_error(text))
    title, raw_url, status = _page_meta(text)
    if raw_url is None:
        raise ReaderUnavailable("invalid_page")
    try:
        final_url, final_origin = normalize_page_url(raw_url)
    except PageUrlError:
        raise ReaderUnavailable("unsupported_redirect") from None
    if final_origin != origin:
        # Every snapshot is checked on its own: the first visit outside the
        # bound origin stops the read and discards any page text, even if a
        # later poll would return to the approved site.
        raise ReaderUnavailable("unsupported_redirect")
    match = _SNAPSHOT_RE.search(text)
    snapshot = match.group(1) if match else ""
    return title or "", final_url, status, _clean_snapshot(snapshot)


def _check_status(status: int | None) -> None:
    if status is None or status < 400:
        return
    if status in (401, 403):
        raise ReaderUnavailable("access_denied")
    if status in (404, 410):
        raise ReaderUnavailable("not_found")
    raise ReaderUnavailable("navigation_error")


def _collect_body(process, deadline: float, budget: float, origin: str, cancel=None
                  ) -> tuple[str, str, str, bool]:
    """Poll shortly for late-rendered content, then return title, URL, text, truncated.

    URL, title and text always come from the same snapshot that passed the
    origin check, so a same-origin redirect is reported with its final address.
    """
    title, final_url, status, content = _snapshot(process, 3, deadline, origin, cancel=cancel)
    _check_status(status)
    dynamic_until = min(deadline, time.monotonic() + min(_DYNAMIC_WAIT_SECONDS, max(0.0, budget - 0.5)))
    previous = None
    while time.monotonic() < dynamic_until:
        if cancel is not None and cancel.is_set():
            raise ReaderUnavailable("browser_unavailable")
        loading = _is_loading_placeholder(content)
        if not loading and len(content) >= 20 and content == previous:
            break
        if time.monotonic() >= dynamic_until:
            break
        previous = content
        if cancel is not None:
            if cancel.wait(_POLL_SECONDS):
                raise ReaderUnavailable("browser_unavailable")
        else:
            time.sleep(_POLL_SECONDS)
        title, final_url, status, content = _snapshot(process, 4, deadline, origin, cancel=cancel)
        _check_status(status)
    if _is_login_wall(title, content):
        raise ReaderUnavailable("login_required")
    if not content or _is_loading_placeholder(content):
        raise ReaderUnavailable("empty_content")
    truncated = len(content) > MAX_CONTENT_CHARS
    if truncated:
        content = content[:MAX_CONTENT_CHARS].rstrip() + "\n… [content truncated]"
    return title, final_url, content, truncated


def normalize_safe(raw: str) -> str:
    try:
        return normalize_page_url(raw)[0]
    except PageUrlError:
        return ""


class ReaderSession:
    """Worker-side owner of the private socket and the single cached read result."""

    def __init__(self, url: str, config, timeout: float):
        self.url = url
        self.config = config
        self.timeout = timeout
        self.result: dict | None = None
        self.token = secrets.token_hex(16)
        self.calls = 0
        self._lock = threading.Lock()
        self._server = None
        self._thread = None
        self._stop = None
        self._cancel = threading.Event()
        self._guard = None
        self._guard_lock = threading.Lock()
        self._conn = None
        self._conn_lock = threading.Lock()
        self._socket_file = None
        self._own_dir = None
        self._link_file = None
        self._directory = None
        self._process_file = None

    @staticmethod
    def _proc_start_time(pid: int):
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            return int(stat_text.rsplit(")", 1)[1].split()[19])
        except (OSError, ValueError, IndexError):
            return None

    def attach(self, directory: Path) -> str:
        """Create the task-private socket and start serving; returns its path.

        The socket file always lives in the managed task directory so crash
        recovery can remove it. When that path is too long for sockaddr_un, we
        bind through a short symlink in the temporary directory instead of
        creating an unmanaged directory there.
        """
        if self._server is not None:
            return self._path
        self._directory = Path(directory)
        self._process_file = self._directory / "reader-process.json"
        self._own_dir = None
        self._socket_file = Path(directory) / "reader.sock"
        path = str(self._socket_file)
        # AF_UNIX paths are short (104 bytes on macOS, 108 on Linux).
        if len(path.encode("utf-8")) > 100:
            base = Path(tempfile.gettempdir())
            if len(str(base)) > 70:
                base = Path("/tmp")
            fd, short = tempfile.mkstemp(prefix="vnxr-", dir=base)
            os.close(fd)
            os.unlink(short)
            os.symlink(str(directory), short)
            self._own_dir = Path(short)
            # Register the short symlink in the task directory so crash
            # recovery can remove it together with the socket file.
            self._link_file = Path(directory) / "reader-link.txt"
            fd = os.open(self._link_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as record:
                record.write(short)
            path = str(self._own_dir / "reader.sock")
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(path)
        except OSError:
            server.close()
            self._remove_short_link()
            raise
        os.chmod(self._socket_file, 0o600)
        server.listen(4)
        server.settimeout(0.2)
        self._server = server
        self._path = path
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="vardnox-reader", daemon=True)
        self._thread.start()
        return path

    def _remove_short_link(self) -> None:
        if self._own_dir is not None:
            try:
                os.unlink(self._own_dir)
            except OSError:
                pass
            self._own_dir = None
        if self._link_file is not None:
            try:
                os.unlink(self._link_file)
            except OSError:
                pass
            self._link_file = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                with self._conn_lock:
                    self._conn = conn
                try:
                    try:
                        conn.settimeout(5)
                        data = b""
                        while not data.endswith(b"\n") and len(data) < 4096:
                            chunk = conn.recv(4096)
                            if not chunk:
                                break
                            data += chunk
                        request = json.loads(data.decode("utf-8")) if data.strip() else {}
                        reply = self.read() if request.get("op") == "read_page" else {"ok": False, "error": "invalid_request"}
                    except Exception:
                        reply = {"ok": False, "error": "invalid_request"}
                    if self._stop.is_set():
                        continue
                    try:
                        conn.sendall((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
                    except OSError:
                        pass
                finally:
                    with self._conn_lock:
                        if self._conn is conn:
                            self._conn = None

    def _register_process(self, guard, output_dir=None) -> None:
        with self._guard_lock:
            self._guard = guard
        if self._process_file is not None and output_dir is not None:
            process = guard.process
            record = {
                "pid": process.pid,
                "pgid": process.pid,
                "start_time": self._proc_start_time(process.pid),
                "output_dir": str(output_dir),
            }
            try:
                fd = os.open(self._process_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as target:
                    json.dump(record, target)
            except OSError:
                pass
        if self._cancel.is_set():
            guard.terminate()

    def _unregister_process(self, guard) -> None:
        with self._guard_lock:
            if self._guard is guard:
                self._guard = None
        if self._process_file is not None:
            try:
                os.unlink(self._process_file)
            except OSError:
                pass

    def read(self) -> dict:
        """Run at most one real navigation per task; later calls reuse the result."""
        with self._lock:
            self.calls += 1
            if self.result is None:
                if self._stop is not None and self._stop.is_set():
                    self.result = {"ok": False, "error": "browser_unavailable"}
                    return dict(self.result)
                try:
                    control = _ReadControl(self._cancel, self._register_process,
                                           self._unregister_process, token=self.token)
                    _READ_CONTROL.control = control
                    try:
                        self.result = read_page(self.url, config=self.config, timeout=self.timeout)
                    finally:
                        _READ_CONTROL.control = None
                except ReaderUnavailable as exc:
                    self.result = {"ok": False, "error": exc.code}
                except ReaderRuntimeError as exc:
                    self.result = {"ok": False, "error": exc.code}
                except Exception:
                    self.result = {"ok": False, "error": "browser_unavailable"}
            return dict(self.result)

    def close(self) -> None:
        """Stop serving and make sure any in-flight MCP group is dead first.

        Returning from close is the precondition for releasing the browser
        session slot: no MCP/Chromium process may outlive it and the managed
        output directory must already be removed.
        """
        self._cancel.set()
        if self._stop is not None:
            self._stop.set()
        with self._conn_lock:
            conn = self._conn
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if self._server is not None:
            try:
                self._server.close()
            except OSError:
                pass
            self._server = None
        with self._guard_lock:
            guard = self._guard
        if guard is not None:
            guard.terminate()
        if self._thread is not None:
            # The read thread exits only after read_page's finally has killed
            # and reaped the process group and removed its temporary output.
            self._thread.join()
            self._thread = None
        with self._guard_lock:
            guard = self._guard
        if guard is not None:
            guard.terminate()
        path = getattr(self, "_path", None)
        if path and self._socket_file is not None:
            # The socket lives in the task directory; unlink so cleanup succeeds.
            try:
                os.unlink(self._socket_file)
            except OSError:
                pass
            self._path = None
        self._remove_short_link()


# --------------------------------------------------------------------------
# MCP stdio server: the only tool is read_page(), backed by the worker socket.
# --------------------------------------------------------------------------

def _request_worker(socket_path: str) -> dict:
    if not socket_path:
        return {"ok": False, "error": "browser_unavailable"}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(300)
            client.connect(socket_path)
            client.sendall(b'{"op":"read_page"}\n')
            data = b""
            while not data.endswith(b"\n"):
                chunk = client.recv(65536)
                if not chunk:
                    break
                data += chunk
    except OSError:
        return {"ok": False, "error": "browser_unavailable"}
    try:
        return json.loads(data.decode("utf-8"))
    except ValueError:
        return {"ok": False, "error": "browser_unavailable"}


def _tools_list() -> dict:
    return {"tools": [{
        "name": "read_page",
        "description": ("Read the single web page approved for this task. Takes no arguments. "
                        "Returns the page title, final URL, read time and visible text."),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    }]}


def _tool_result(reply: dict) -> dict:
    if reply.get("ok"):
        lines = [
            f"Title: {reply.get('title', '')}",
            f"URL: {reply.get('url', '')}",
            f"Read at: {reply.get('read_at', '')}",
        ]
        if reply.get("truncated"):
            lines.append("Note: the page content was truncated.")
        lines.extend(["", reply.get("content", "")])
        return {"content": [{"type": "text", "text": "\n".join(lines)}], "isError": False}
    code = reply.get("error", "browser_unavailable")
    return {"content": [{"type": "text", "text": f"Could not read the page: {failure_message(code)}"}],
            "isError": True}


def _handle(message: dict, socket_path: str) -> dict | None:
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        result = {
            "protocolVersion": _AUTH_PROTOCOL,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": _SERVER_NAME, "version": "1"},
        }
    elif method == "notifications/initialized":
        return None
    elif method == "tools/list":
        result = _tools_list()
    elif method == "tools/call":
        params = message.get("params") or {}
        if params.get("name") != "read_page":
            result = {"content": [{"type": "text", "text": "Unknown tool."}], "isError": True}
        elif params.get("arguments"):
            result = {"content": [{"type": "text", "text": "read_page takes no arguments."}],
                      "isError": True}
        else:
            result = _tool_result(_request_worker(socket_path))
    elif method == "ping":
        result = {}
    elif request_id is None:
        return None
    else:
        return {"jsonrpc": "2.0", "id": request_id,
                "error": {"code": -32601, "message": "Unsupported method"}}
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def check_surface(handle, names: set[str]) -> None:
    """Reject a changed reader before answering the client's initialize request."""
    def probe(method):
        return handle({"id": 1, "method": method, "params": {"uri": "test://blocked"}}, "")

    capabilities = probe("initialize")["result"]["capabilities"]
    tools = probe("tools/list")["result"]["tools"]
    if (capabilities != {"tools": {"listChanged": False}}
            or sorted(tool["name"] for tool in tools) != sorted(names)
            or any(probe(method).get("error", {}).get("code") != -32601
                   for method in ("resources/list", "resources/templates/list", "resources/read"))):
        raise RuntimeError("Unexpected restricted reader capabilities")


def serve(socket_path: str) -> int:
    check_surface(_handle, {"read_page"})
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        reply = _handle(message, socket_path)
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


def check_reader(browser) -> None:
    """Restricted-mode preflight: configuration must be complete and safe."""
    cfg = browser.config
    if cfg.mode not in ("slack_dm", "public_web"):
        return
    if not cfg.enabled or cfg.command is None:
        raise RuntimeError("Restricted browser mode is not fully configured")
    if not cfg.headless:
        raise RuntimeError("Restricted browser mode requires headless browsing")
    if cfg.mode == "slack_dm":
        if not cfg.allowed_origins:
            raise RuntimeError("Restricted browser mode is not fully configured")
        for origin in cfg.allowed_origins:
            if normalize_origin(origin) != origin:
                raise RuntimeError("Restricted browser origin list is invalid")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "serve":
        raise SystemExit(serve(sys.argv[2]))
    print("usage: browser_reader.py serve <socket>", file=sys.stderr)
    raise SystemExit(2)
