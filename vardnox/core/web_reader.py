"""Controlled public-web reader: search, cross-site reading and safe actions.

The model never receives raw Playwright MCP tools. It can only call three
worker-side tools:

* ``search_web(query)`` - search a configured public search page and return
  result links/snippets (marked as unverified snippets);
* ``open_page(url|ref)`` - validate a public HTTPS target (DNS resolution,
  redirects and every subsequent snapshot) and return the read body;
* ``web_action(action, ref, text)`` - a small allowlist of read-only actions
  (click links/safe controls, scroll, expand, paginate, sort, filter, type a
  public query and submit a search, switch tabs).

Login is never performed, external writes are blocked, and each task gets a
fresh browser process that is terminated with its whole process group.
"""

import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import stat
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote_plus, urljoin, urlsplit, urlunsplit

try:
    from . import _task_files
    from . import browser_reader as base
    from .browser_reader import (
        MAX_CONTENT_CHARS, ReaderRuntimeError, ReaderUnavailable, browser_environment,
        _clean_snapshot, _is_login_wall, _is_loading_placeholder, _page_meta, _parse_error,
        _rpc, _terminate_group, _tool_text,
    )
except ImportError:  # Launched directly by the MCP stdio server.
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from vardnox.core import _task_files
    from vardnox.core import browser_reader as base
    from vardnox.core.browser_reader import (
        MAX_CONTENT_CHARS, ReaderRuntimeError, ReaderUnavailable, browser_environment,
        _clean_snapshot, _is_login_wall, _is_loading_placeholder, _page_meta, _parse_error,
        _rpc, _terminate_group, _tool_text,
    )

MAX_QUERY_CHARS = 200
MAX_INPUT_CHARS = 200
MAX_SNIPPET_CHARS = 300
MAX_PAGE_TEXT = 8000
_ALLOWED_ACTIONS = {"click", "scroll", "expand", "next_page", "sort", "filter",
                    "type", "submit", "switch_tab"}
_CLICK_ACTIONS = {"click", "expand", "next_page", "sort", "filter"}
_WRITE_WORDS = (
    "delete", "remove", "publish", "send", "post", "buy", "pay", "checkout", "upload",
    "logout", "log out", "sign out", "sign in", "login", "log in", "register", "subscribe",
    "删除", "发布", "发送", "购买", "支付", "付款", "上传", "下单", "提交订单", "退出",
    "登录", "注册", "订阅", "保存",
)
_LINK_RE = re.compile(
    r'-\s+link\s+"([^"]*)"[^\n]*\[ref=([^\]]+)\][^\n]*\n\s*-\s+/url:\s*(\S+)')
_CONTROL_RE = re.compile(
    r'-\s+(button|textbox|searchbox)\s+"([^"]*)"[^\n]*\[ref=([^\]]+)\]')
_PRIVATE_HOST_SUFFIXES = (".local", ".internal", ".localhost", ".home", ".lan")
# Snapshot settle heuristic for real Playwright MCP (late client-side rendering).
_SETTLE_POLL_SECONDS = 0.15
_SETTLE_NAV_MIN_SECONDS = 1.5
_SETTLE_ACTION_MIN_SECONDS = 1.0
_SETTLE_STABLE_POLLS = 2


def _failure_text(code: str) -> str:
    return {
        "page_unreachable": "无法连接该网页。",
        "access_denied": "站点拒绝访问该页面。",
        "not_found": "该页面不存在。",
        "login_required": "该页面需要登录后才能查看，本次不开放登录。",
        "empty_content": "页面没有可读正文。",
        "navigation_timeout": "页面加载超时。",
        "navigation_error": "浏览器加载页面失败。",
        "unsupported_redirect": "页面跳转到了不允许的地址。",
        "invalid_page": "页面地址或内容无法安全读取。",
        "browser_unavailable": "浏览器暂不可用。",
        "browser_runtime": "浏览器运行时异常退出。",
        "limit_reached": "已达到本任务的浏览限额。",
        "action_not_allowed": "该操作不在允许的只读动作范围内。",
        "progress_paused": "切换接口后进度已保存，不能重复执行操作，请基于已核验结果回答。",
        "progress_uncertain": "上一个操作的效果无法确认，已停止，不重复执行。",
    }.get(code, "浏览失败。")


def _is_public_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return addr.is_global and not (addr.is_private or addr.is_loopback or addr.is_link_local
                                   or addr.is_multicast or addr.is_reserved or addr.is_unspecified)


def _resolve_public(host: str) -> None:
    """Raise ValueError unless every resolved address is a public unicast address."""
    infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not infos:
        raise ValueError("no address")
    for info in infos:
        ip = info[4][0]
        if not _is_public_ip(ip):
            raise ValueError("non-public address")


def validate_public_url(raw: str) -> str:
    """Validate an HTTPS public-web address; return its canonical form."""
    if not isinstance(raw, str) or not raw or len(raw) > 2048:
        raise ValueError("invalid_url")
    if any(ord(ch) <= 32 or ord(ch) >= 127 for ch in raw) or "\\" in raw:
        raise ValueError("invalid_url")
    parts = urlsplit(raw)
    if parts.scheme.lower() != "https":
        raise ValueError("https_required")
    if parts.username or parts.password:
        raise ValueError("credentials_not_allowed")
    host = (parts.hostname or "").lower()
    if not host or host == "localhost" or host.endswith(_PRIVATE_HOST_SUFFIXES):
        raise ValueError("invalid_url")
    if host in ("metadata.google.internal", "metadata"):
        raise ValueError("invalid_url")
    # IP literals are rejected outright to avoid SSRF and metadata access.
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("invalid_url")
    if parts.port not in (None, 443):
        raise ValueError("port_not_allowed")
    try:
        _resolve_public(host)
    except Exception:
        raise ValueError("non_public_host") from None
    path = parts.path or "/"
    return urlunsplit(("https", host, path, parts.query, ""))


def _basic_https_url(raw: str) -> bool:
    if not isinstance(raw, str) or len(raw) > 2048:
        return False
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    return (parts.scheme == "https" and bool(host) and not parts.username and not parts.password
            and parts.port in (None, 443) and host != "localhost"
            and not host.endswith(_PRIVATE_HOST_SUFFIXES) and host not in ("metadata", "metadata.google.internal"))


def _web_mcp_arguments(config) -> list[str]:
    args = list(config.args)
    if config.headless:
        args.append("--headless")
    args.extend([
        "--isolated",
        "--timeout-navigation", str(config.navigation_timeout_seconds * 1000),
        "--idle-timeout", str(config.idle_timeout_seconds * 1000),
        "--no-webmcp",
        "--block-service-workers",
        "--output-dir", "",
    ])
    return args


def _parse_elements(text: str):
    links = []
    for match in _LINK_RE.finditer(text):
        label, ref, url = match.group(1).strip(), match.group(2).strip(), match.group(3).strip()
        links.append({"role": "link", "label": label[:120], "ref": ref, "url": url})
    controls = []
    for match in _CONTROL_RE.finditer(text):
        controls.append({"role": match.group(1), "label": match.group(2).strip()[:120],
                         "ref": match.group(3).strip()})
    return links, controls


def _remove_output_dir(output_dir: str) -> None:
    """Remove one managed per-task browser output directory and its contents.

    Only a directory created by this module (expected prefix, owner, mode
    1733, directly inside the temp dir) is touched. Symlinks are unlinked,
    never followed, so files outside stay intact.
    """
    try:
        path = Path(output_dir)
        parent = os.path.realpath(path.parent)
        expected = os.path.realpath(tempfile.gettempdir())
        info = os.lstat(path)
        inside_temp = parent == expected or parent.startswith(expected + os.sep)
        if not (inside_temp and path.name.startswith("vardnox-web-")
                and stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
                and stat.S_IMODE(info.st_mode) == 0o1733):
            return
        for entry in os.scandir(path):
            if entry.is_symlink() or entry.is_file(follow_symlinks=False):
                os.unlink(entry.path)
            elif entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path)
        os.rmdir(path)
    except OSError:
        pass


def _parse_tabs(listing: str) -> dict:
    """Parse a browser_tabs list into {index: url-or-None}."""
    tabs = {}
    for line in (listing or "").splitlines():
        text = line.strip()
        if not text:
            continue
        match = re.match(r"^-?\s*\[?(\d+)\]?\s*[:.]?\s*(.*)$", text)
        if not match:
            continue
        index = int(match.group(1))
        found = re.search(r"(https?://[^\s\)\]]+)", match.group(2))
        tabs[index] = found.group(1).rstrip(".,") if found else None
    return tabs


def _snippet(text: str, marker: str) -> str:
    """Best-effort short snippet from a search page's cleaned text."""
    index = text.find(marker)
    if index < 0:
        return ""
    return text[index:index + MAX_SNIPPET_CHARS].replace("\n", " ").strip()


class WebSession:
    """Worker-side owner of the browser process, tool socket and trusted progress."""

    def __init__(self, binding: dict, config, timeout: float, url_validator=None):
        self.query = binding.get("query") or ""
        self.seed_url = binding.get("seed_url")
        self.config = config
        self.timeout = timeout
        self._validate_url = url_validator or validate_public_url
        self.token = secrets.token_hex(16)
        self.deadline = time.monotonic() + max(1.0, float(timeout))
        self.progress = binding.get("progress") or {}
        # A session that resumed from a previous attempt's saved progress may
        # only replay cached observations; any new read or action is paused.
        self._resumed = bool(binding.get("progress"))
        self.progress.setdefault("reads", {})
        self.progress.setdefault("searches", {})
        self.progress.setdefault("actions", {})
        self.progress.setdefault("refs", {})
        self.progress.setdefault("uncertain", False)
        self.sources = []
        self.actions = []
        self.searches = []
        self._call_seq = {}
        self._lock = threading.Lock()
        self._server = None
        self._thread = None
        self._stop = None
        self._conn = None
        self._conn_lock = threading.Lock()
        self._process = None
        self._output_dir = None
        self._socket_file = None
        self._own_dir = None
        self._link_file = None
        self._process_file = None
        self._directory = None
        self._refs = {}
        self._last_page = None
        self._typed_ref = None
        self._pages = 0
        self._sites = set()
        self._action_count = 0
        self._last_failure = None
        self._result = None
        self._directory = None

    # ---- socket server (same pattern as ReaderSession) -------------------
    def attach(self, directory: Path) -> str:
        if self._server is not None:
            return self._path
        self._directory = Path(directory)
        self._process_file = self._directory / "reader-process.json"
        self._socket_file = self._directory / "reader.sock"
        path = str(self._socket_file)
        if len(path.encode("utf-8")) > 100:
            base_dir = Path(tempfile.gettempdir())
            if len(str(base_dir)) > 70:
                base_dir = Path("/tmp")
            fd, short = tempfile.mkstemp(prefix="vnxw-", dir=base_dir)
            os.close(fd)
            os.unlink(short)
            os.symlink(str(directory), short)
            self._own_dir = Path(short)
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
        self._thread = threading.Thread(target=self._loop, name="vardnox-web", daemon=True)
        self._thread.start()
        return path

    def _remove_short_link(self):
        for path in (self._own_dir, self._link_file):
            if path is not None:
                try:
                    os.unlink(path)
                except OSError:
                    pass
        self._own_dir = None
        self._link_file = None

    def _loop(self):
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
                        while not data.endswith(b"\n") and len(data) < 65536:
                            chunk = conn.recv(65536)
                            if not chunk:
                                break
                            data += chunk
                        request = json.loads(data.decode("utf-8")) if data.strip() else {}
                        reply = self.dispatch(request)
                    except Exception:
                        reply = {"ok": False, "error": "browser_unavailable"}
                    if not self._stop.is_set():
                        try:
                            conn.sendall((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
                        except OSError:
                            pass
                finally:
                    with self._conn_lock:
                        if self._conn is conn:
                            self._conn = None

    # ---- MCP child --------------------------------------------------------
    def _ensure_process(self):
        if self._process is not None and self._process.poll() is None:
            return self._process
        if self._process is not None:
            # The previous MCP process died unexpectedly.
            raise ReaderRuntimeError("browser_runtime")
        output_dir = tempfile.mkdtemp(prefix="vardnox-web-")
        os.chmod(output_dir, 0o1733)
        args = _web_mcp_arguments(self.config)
        args[args.index("--output-dir") + 1] = output_dir
        try:
            process = base.subprocess.Popen(
                [self.config.command, *args], stdin=base.subprocess.PIPE,
                stdout=base.subprocess.PIPE, stderr=base.subprocess.DEVNULL,
                env=browser_environment(self.config), start_new_session=True, text=True, bufsize=1,
            )
        except OSError:
            os.rmdir(output_dir)
            raise ReaderUnavailable("browser_unavailable") from None
        self._process = process
        self._output_dir = output_dir
        if self._process_file is not None:
            try:
                fd = os.open(self._process_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as target:
                    json.dump({"pid": process.pid, "pgid": process.pid,
                               "start_time": _task_files._proc_start_time(process.pid),
                               "output_dir": output_dir}, target)
            except OSError:
                pass
        deadline = min(self.deadline, time.monotonic() + 20)
        _rpc(process, 1, "initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "vardnox-web", "version": "1"},
        }, deadline=deadline)
        _rpc(process, None, "notifications/initialized", {}, deadline=deadline)
        return process

    def _call(self, name: str, arguments: dict, deadline: float | None = None):
        process = self._ensure_process()
        deadline = min(self.deadline, deadline or time.monotonic() + self.config.navigation_timeout_seconds)
        result = _rpc(process, 7, "tools/call", {"name": name, "arguments": arguments},
                      deadline=deadline)
        text = _tool_text(result)
        if result.get("isError"):
            raise ReaderUnavailable(_parse_error(text))
        return text

    def _raw_snapshot(self) -> str:
        text = self._call("browser_snapshot", {})
        title, raw_url, status = _page_meta(text)
        if raw_url is None:
            raise ReaderUnavailable("invalid_page")
        try:
            final_url = self._validate_url(raw_url)
        except ValueError:
            raise ReaderUnavailable("unsupported_redirect") from None
        if status is not None and status >= 400:
            if status in (401, 403):
                raise ReaderUnavailable("access_denied")
            if status in (404, 410):
                raise ReaderUnavailable("not_found")
            raise ReaderUnavailable("navigation_error")
        match = base._SNAPSHOT_RE.search(text)
        snapshot = match.group(1) if match else ""
        return text, snapshot, title or "", final_url

    def _settle_snapshot(self, state, deadline: float, *, settle: bool, min_seconds: float = 0.0):
        """Wait for late-rendered page content and loading placeholders.

        Playwright MCP returns a snapshot file reference from navigate/action
        calls; the first inline snapshot may be captured before client-side
        rendering finishes (search result lists, async widgets). When
        ``settle`` is set, keep polling until the snapshot stays identical for
        several consecutive polls and a minimum interval has passed.
        Loading placeholders always keep polling until the deadline.
        """
        text, snapshot, title, final_url = state
        content = _clean_snapshot(snapshot)
        started = time.monotonic()
        stable = 0
        last = snapshot
        while time.monotonic() < deadline:
            placeholder = not content or _is_loading_placeholder(content)
            if not placeholder:
                if not settle:
                    break
                if (stable >= _SETTLE_STABLE_POLLS
                        and time.monotonic() - started >= min_seconds):
                    break
            time.sleep(_SETTLE_POLL_SECONDS)
            text, snapshot, title, final_url = self._raw_snapshot()
            content = _clean_snapshot(snapshot)
            if snapshot == last:
                stable += 1
            else:
                stable = 0
                last = snapshot
        return text, snapshot, title, final_url, content

    def _navigate(self, url: str) -> dict:
        text = self._call("browser_navigate", {"url": url})
        title, raw_url, status = _page_meta(text)
        if raw_url is None:
            raise ReaderUnavailable("invalid_page")
        try:
            final_url = self._validate_url(raw_url)
        except ValueError:
            raise ReaderUnavailable("unsupported_redirect") from None
        if status is not None and status >= 400:
            if status in (401, 403):
                raise ReaderUnavailable("access_denied")
            if status in (404, 410):
                raise ReaderUnavailable("not_found")
            raise ReaderUnavailable("navigation_error")
        match = base._SNAPSHOT_RE.search(text)
        inline = match.group(1) if match else None
        if inline is not None:
            snapshot = inline
        else:
            # Real Playwright MCP only returns a snapshot file reference from
            # browser_navigate; fetch the inline snapshot explicitly.
            text, snapshot, title, final_url = self._raw_snapshot()
        # Wait briefly for late-rendered content (never accept a loading placeholder).
        dynamic_until = min(self.deadline, time.monotonic() + 5.0)
        text, snapshot, title, final_url, content = self._settle_snapshot(
            (text, snapshot, title, final_url), dynamic_until, settle=inline is None,
            min_seconds=_SETTLE_NAV_MIN_SECONDS)
        if _is_login_wall(title, content):
            raise ReaderUnavailable("login_required")
        if not content or _is_loading_placeholder(content):
            raise ReaderUnavailable("empty_content")
        links, controls = _parse_elements(snapshot)
        self._refs = {}
        for item in links + controls:
            self._refs[item["ref"]] = item
            self.progress["refs"][item["ref"]] = item
        return {"url": final_url, "title": title, "content": content,
                "links": links, "controls": controls, "raw": snapshot,
                "read_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}

    # ---- tool implementations --------------------------------------------
    def dispatch(self, request: dict) -> dict:
        op = request.get("op")
        args = request.get("arguments") or {}
        with self._lock:
            try:
                if op == "search_web":
                    return self._search_web(str(args.get("query", "")))
                if op == "open_page":
                    return self._open_page(str(args.get("url", "")), str(args.get("ref", "")))
                if op == "web_action":
                    return self._web_action(str(args.get("action", "")), str(args.get("ref", "")),
                                            str(args.get("text", "")))
                return {"ok": False, "error": "invalid_request"}
            except ReaderUnavailable as exc:
                self._last_failure = exc.code
                return {"ok": False, "error": exc.code}
            except ReaderRuntimeError as exc:
                self._last_failure = exc.code
                self.progress["uncertain"] = True
                return {"ok": False, "error": exc.code}
            except Exception:
                self._last_failure = "browser_unavailable"
                return {"ok": False, "error": "browser_unavailable"}

    def _budget_ok(self) -> bool:
        return time.monotonic() < self.deadline

    def _check_query(self, query: str) -> str:
        query = re.sub(r"\s+", " ", query or "").strip()
        if not query or len(query) > MAX_QUERY_CHARS or any(ord(ch) < 32 for ch in query):
            raise ReaderUnavailable("invalid_page")
        return query

    def _search_web(self, query: str) -> dict:
        query = self._check_query(query)
        if query in self.progress["searches"]:
            return self.progress["searches"][query]
        if self.progress["uncertain"]:
            return {"ok": False, "error": "progress_uncertain"}
        if self._resumed:
            return {"ok": False, "error": "progress_paused"}
        if not self._budget_ok():
            return {"ok": False, "error": "limit_reached"}
        if self._pages + 1 > self.config.max_pages:
            return {"ok": False, "error": "limit_reached"}
        search_url = self.config.search_url.replace("{query}", quote_plus(query))
        try:
            validate_public_url(search_url)
        except ValueError:
            return {"ok": False, "error": "invalid_page"}
        self._pages += 1
        self._typed_ref = None
        try:
            page = self._navigate(search_url)
        except ReaderUnavailable as exc:
            self._last_failure = exc.code
            reply = {"ok": False, "error": exc.code}
            self.progress["searches"][query] = reply
            return reply
        results = []
        seen_hosts = set()
        search_host = urlsplit(page["url"]).hostname
        for item in page["links"]:
            url = item.get("url") or ""
            if not _basic_https_url(url):
                continue
            host = urlsplit(url).hostname
            if host == search_host or host in seen_hosts:
                continue
            seen_hosts.add(host)
            results.append({"title": item["label"] or url, "url": url, "ref": item["ref"],
                            "snippet": _snippet(page["content"], item["label"]) if item["label"] else ""})
            if len(results) >= 10:
                break
        for result in results:
            entry = {"role": "link", "label": result["title"],
                     "ref": result["ref"], "url": result["url"]}
            self._refs[result["ref"]] = entry
            self.progress["refs"][result["ref"]] = entry
        reply = {"ok": True, "query": query, "search_url": page["url"], "results": results,
                 "note": "以下为搜索结果摘要（未打开正文，不能作为已核验事实）。"}
        self.progress["searches"][query] = reply
        self.searches.append({"query": query, "url": page["url"], "results": len(results)})
        return reply

    def _open_page(self, url: str, ref: str) -> dict:
        if self.progress["uncertain"]:
            return {"ok": False, "error": "progress_uncertain"}
        if ref:
            item = self._refs.get(ref) or self.progress["refs"].get(ref)
            if item is None or item.get("role") != "link" or not item.get("url"):
                return {"ok": False, "error": "invalid_page"}
            url = item["url"]
        try:
            url = self._validate_url(url)
        except ValueError as exc:
            return {"ok": False, "error": str(exc) if str(exc) in (
                "https_required", "credentials_not_allowed", "port_not_allowed") else "invalid_page"}
        cached = self.progress["reads"].get(url)
        if cached is not None:
            if cached.get("ok") and cached.get("url"):
                source = {"url": cached["url"], "title": cached.get("title", ""),
                          "read_at": cached.get("read_at", ""), "http_status": 200}
                if all(item["url"] != source["url"] for item in self.sources):
                    self.sources.append(source)
            return cached
        if self._resumed:
            return {"ok": False, "error": "progress_paused"}
        host = urlsplit(url).hostname
        if self._pages + 1 > self.config.max_pages:
            return {"ok": False, "error": "limit_reached"}
        if host not in self._sites and len(self._sites) + 1 > self.config.max_sites:
            return {"ok": False, "error": "limit_reached"}
        if not self._budget_ok():
            return {"ok": False, "error": "limit_reached"}
        self._pages += 1
        self._typed_ref = None
        try:
            page = self._navigate(url)
        except ReaderUnavailable as exc:
            self._last_failure = exc.code
            reply = {"ok": False, "error": exc.code}
            self.progress["reads"][url] = reply
            return reply
        final_host = urlsplit(page["url"]).hostname
        if final_host not in self._sites and len(self._sites) + 1 > self.config.max_sites:
            # A redirect landed on a site beyond the budget: stop, keep nothing.
            self._sites.add(host)
            reply = {"ok": False, "error": "limit_reached"}
            self.progress["reads"][url] = reply
            self._last_failure = "limit_reached"
            return reply
        self._sites.add(host)
        self._sites.add(final_host)
        self._last_page = page
        links = []
        for item in page["links"]:
            if _basic_https_url(item.get("url") or ""):
                links.append({"title": item["label"], "ref": item["ref"], "url": item["url"]})
        controls = [c for c in page["controls"]]
        content = page["content"]
        truncated = len(content) > MAX_PAGE_TEXT
        if truncated:
            content = content[:MAX_PAGE_TEXT].rstrip() + "\n… [content truncated]"
        source = {"url": page["url"], "title": page["title"], "read_at": page["read_at"],
                  "http_status": 200}
        if all(s["url"] != source["url"] for s in self.sources):
            self.sources.append(source)
        reply = {"ok": True, "url": page["url"], "title": page["title"],
                 "read_at": page["read_at"], "content": content, "truncated": truncated,
                 "links": links[:40], "controls": controls[:40],
                 "note": "以下为已打开页面的正文（可作为已核验事实，请标注来源）。"}
        self.progress["reads"][url] = reply
        return reply

    def _target_allowed(self, url: str) -> bool:
        """True when opening `url` would stay inside the page and site budgets."""
        host = urlsplit(url).hostname or ""
        if self._pages + 1 > self.config.max_pages:
            return False
        if host not in self._sites and len(self._sites) + 1 > self.config.max_sites:
            return False
        return True

    def _web_action(self, action: str, ref: str, text: str) -> dict:
        if action not in _ALLOWED_ACTIONS:
            return {"ok": False, "error": "action_not_allowed"}
        if self.progress["uncertain"]:
            return {"ok": False, "error": "progress_uncertain"}
        if action == "scroll":
            # Scrolling is repeatable inside one attempt; every occurrence gets
            # its own replay slot so a resumed attempt replays them in order.
            seq = self._call_seq.get("scroll", 0) + 1
            self._call_seq["scroll"] = seq
            key = f"scroll|{ref}|{text}|{seq}"
        else:
            key = f"{action}|{ref}|{text}"
        if key in self.progress["actions"]:
            cached = self.progress["actions"][key]
            if cached.get("ok") and cached.get("url"):
                source = {"url": cached["url"], "title": cached.get("title", ""),
                          "read_at": cached.get("read_at", ""), "http_status": 200}
                if all(item["url"] != source["url"] for item in self.sources):
                    self.sources.append(source)
            return cached
        if self._resumed:
            return {"ok": False, "error": "progress_paused"}
        if self._last_page is None:
            return {"ok": False, "error": "invalid_page"}
        if self._action_count + 1 > self.config.max_actions or not self._budget_ok():
            return {"ok": False, "error": "limit_reached"}
        item = self._refs.get(ref) if ref else None
        if action in _CLICK_ACTIONS:
            if item is None or item.get("role") not in ("link", "button"):
                return {"ok": False, "error": "invalid_page"}
            label = (item.get("label") or "").lower()
            if any(word in label for word in _WRITE_WORDS):
                return {"ok": False, "error": "action_not_allowed"}
            if item.get("url"):
                try:
                    target = validate_public_url(item["url"])
                except ValueError:
                    return {"ok": False, "error": "invalid_page"}
                # Refuse the click itself when its target would exceed a budget.
                if not self._target_allowed(target):
                    return {"ok": False, "error": "limit_reached"}
            arguments = {"element": item.get("label") or ref, "target": ref}
            tool = "browser_click"
        elif action == "scroll":
            tool, arguments = "browser_press_key", {"key": "PageDown"}
        elif action == "type":
            if item is None or item.get("role") not in ("textbox", "searchbox"):
                return {"ok": False, "error": "action_not_allowed"}
            label = (item.get("label") or "").strip()
            # An unnamed box or one labelled as a write action cannot be trusted
            # to be a public search condition.
            if not label or any(word in label.lower() for word in _WRITE_WORDS):
                return {"ok": False, "error": "action_not_allowed"}
            text = (text or "").strip()
            if not text or len(text) > MAX_INPUT_CHARS or any(ord(ch) < 32 for ch in text):
                return {"ok": False, "error": "invalid_page"}
            if any(word in text.lower() for word in _WRITE_WORDS):
                return {"ok": False, "error": "action_not_allowed"}
            tool, arguments = "browser_type", {"element": item.get("label") or ref, "target": ref, "text": text}
        elif action == "submit":
            if self._typed_ref is None:
                return {"ok": False, "error": "action_not_allowed"}
            tool, arguments = "browser_press_key", {"key": "Enter"}
        elif action == "switch_tab":
            tool, arguments = "browser_tabs", {"action": "list"}
        else:
            return {"ok": False, "error": "action_not_allowed"}
        if action != "type":
            # Any other action may move focus, page or tab; a later Enter must
            # never be delivered to whatever happens to own focus by then.
            self._typed_ref = None
        self._action_count += 1
        try:
            if action == "switch_tab":
                try:
                    index = int((text or "0").strip())
                except ValueError:
                    return {"ok": False, "error": "action_not_allowed"}
                if index < 0:
                    return {"ok": False, "error": "action_not_allowed"}
                listing = self._call("browser_tabs", {"action": "list"})
                tabs = _parse_tabs(listing)
                # Every open tab must be a parseable public HTTPS address and the
                # requested index must exist before anything is selected.
                if not tabs or any(not url for url in tabs.values()):
                    return {"ok": False, "error": "action_not_allowed"}
                for url in tabs.values():
                    try:
                        validate_public_url(url)
                    except ValueError:
                        return {"ok": False, "error": "action_not_allowed"}
                if index not in tabs:
                    return {"ok": False, "error": "action_not_allowed"}
                if not self._target_allowed(tabs[index]):
                    return {"ok": False, "error": "limit_reached"}
                self._call("browser_tabs", {"action": "select", "index": index})
                page = self._navigate_current()
            else:
                self._call(tool, arguments)
                if action in _CLICK_ACTIONS or action == "submit":
                    self._check_tabs()
                page = self._navigate_current()
        except ReaderUnavailable as exc:
            self._last_failure = exc.code
            self.progress["uncertain"] = True
            reply = {"ok": False, "error": exc.code}
            self.progress["actions"][key] = reply
            return reply
        except ReaderRuntimeError:
            self.progress["uncertain"] = True
            raise
        final_host = urlsplit(page["url"]).hostname or ""
        if final_host not in self._sites and len(self._sites) + 1 > self.config.max_sites:
            # The action landed on a site beyond the budget: stop without
            # recording the page as a verified source.
            reply = {"ok": False, "error": "limit_reached"}
            self.progress["actions"][key] = reply
            self._last_failure = "limit_reached"
            return reply
        if action == "type":
            self._typed_ref = ref
        if page["url"] != (self._last_page or {}).get("url"):
            self._pages += 1
        self._sites.add(final_host)
        self._last_page = page
        links = [{"title": i["label"], "ref": i["ref"], "url": i["url"]}
                 for i in page["links"] if _basic_https_url(i.get("url") or "")]
        reply = {"ok": True, "action": action, "url": page["url"], "title": page["title"],
                 "read_at": page["read_at"], "content": page["content"][:MAX_PAGE_TEXT],
                 "links": links[:40], "controls": page["controls"][:40]}
        if page["url"] not in [s["url"] for s in self.sources]:
            self.sources.append({"url": page["url"], "title": page["title"],
                                 "read_at": page["read_at"], "http_status": 200})
        self.actions.append({"action": action, "ref": ref, "url": page["url"], "outcome": "ok"})
        self.progress["actions"][key] = reply
        return reply

    def _check_tabs(self) -> None:
        """Reject any open tab (including a newly opened window) pointing off the public web."""
        try:
            listing = self._call("browser_tabs", {"action": "list"})
        except (ReaderUnavailable, ReaderRuntimeError):
            return
        for line in listing.splitlines():
            match = re.search(r"https://[^\s\)\]]+", line)
            if not match:
                continue
            try:
                validate_public_url(match.group(0).rstrip(".,"))
            except ValueError:
                raise ReaderUnavailable("unsupported_redirect") from None

    def _navigate_current(self) -> dict:
        """Snapshot the page after an action and validate it is still public."""
        text, snapshot, title, final_url = self._raw_snapshot()
        dynamic_until = min(self.deadline, time.monotonic() + 2.0)
        text, snapshot, title, final_url, content = self._settle_snapshot(
            (text, snapshot, title, final_url), dynamic_until, settle=True,
            min_seconds=_SETTLE_ACTION_MIN_SECONDS)
        if _is_login_wall(title, content):
            raise ReaderUnavailable("login_required")
        if not content:
            raise ReaderUnavailable("empty_content")
        links, controls = _parse_elements(snapshot)
        self._refs = {}
        for item in links + controls:
            self._refs[item["ref"]] = item
            self.progress["refs"][item["ref"]] = item
        return {"url": final_url, "title": title, "content": content,
                "links": links, "controls": controls,
                "read_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}

    # ---- result / cleanup -------------------------------------------------
    def snapshot_progress(self) -> dict:
        return self.progress

    def result(self) -> dict | None:
        if self._result is None:
            if self.sources:
                self._result = {"ok": True, "category": "web", "token": self.token,
                                "sources": list(self.sources), "actions": list(self.actions),
                                "searches": list(self.searches)}
            else:
                error = self._last_failure
                if error is None:
                    error = "browser_no_read"
                self._result = {"ok": False, "error": error, "token": self.token,
                                "sources": [], "actions": list(self.actions),
                                "searches": list(self.searches)}
        return dict(self._result)

    def close(self):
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
        if self._process is not None:
            _terminate_group(self._process)
            self._process = None
        if self._output_dir is not None:
            _remove_output_dir(self._output_dir)
            self._output_dir = None
        if self._process_file is not None:
            try:
                os.unlink(self._process_file)
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        path = getattr(self, "_path", None)
        if path and self._socket_file is not None:
            try:
                os.unlink(self._socket_file)
            except OSError:
                pass
            self._path = None
        self._remove_short_link()


# ---------------------------------------------------------------------------
# MCP stdio adapter exposed to Codex: only search_web / open_page / web_action
# ---------------------------------------------------------------------------
def _request_worker(socket_path: str, op: str, arguments: dict) -> dict:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(300)
            client.connect(socket_path)
            client.sendall((json.dumps({"op": op, "arguments": arguments}, ensure_ascii=False)
                            + "\n").encode("utf-8"))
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


def _tools() -> dict:
    return {"tools": [
        {"name": "search_web", "description": "Search public web pages. Returns result titles, URLs, refs and unverified snippets.",
         "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"], "additionalProperties": False}},
        {"name": "open_page", "description": "Open one public HTTPS page and return its readable body, links and controls.",
         "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}, "ref": {"type": "string"}}, "additionalProperties": False}},
        {"name": "web_action", "description": "Perform a controlled read-only page action: click, scroll, expand, next_page, sort, filter, type, submit or switch_tab.",
         "inputSchema": {"type": "object", "properties": {"action": {"type": "string"}, "ref": {"type": "string"}, "text": {"type": "string"}}, "required": ["action"], "additionalProperties": False}},
    ]}


def _format(reply: dict) -> dict:
    if reply.get("ok"):
        return {"content": [{"type": "text", "text": json.dumps(reply, ensure_ascii=False)}], "isError": False}
    return {"content": [{"type": "text", "text": f"Could not complete: {_failure_text(reply.get('error', 'browser_unavailable'))} ({reply.get('error', 'browser_unavailable')})"}], "isError": True}


def _handle(message: dict, socket_path: str):
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": {"name": "vardnox_web", "version": "1"}}
    elif method == "notifications/initialized":
        return None
    elif method == "tools/list":
        result = _tools()
    elif method == "tools/call":
        params = message.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        if name not in ("search_web", "open_page", "web_action"):
            result = {"content": [{"type": "text", "text": "Unknown tool."}], "isError": True}
        else:
            result = _format(_request_worker(socket_path, name, args))
    elif method == "ping":
        result = {}
    elif request_id is None:
        return None
    else:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Unsupported method"}}
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def serve(socket_path: str) -> int:
    base.check_surface(_handle, {"search_web", "open_page", "web_action"})
    for line in base.sys.stdin:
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
            base.sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            base.sys.stdout.flush()
    return 0


if __name__ == "__main__":
    import sys
    if len(sys.argv) == 3 and sys.argv[1] == "serve":
        raise SystemExit(serve(sys.argv[2]))
    print("usage: web_reader.py serve <socket>", file=sys.stderr)
    raise SystemExit(2)
