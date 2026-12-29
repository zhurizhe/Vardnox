"""Restricted single-page reader: URL policy, environment isolation, credential shape."""

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from vardnox.core.browser import (
    Browser, BrowserConfig, PageUrlError, load_browser_config, normalize_origin,
    normalize_page_url,
)
from vardnox.core.browser_reader import (
    MAX_CONTENT_CHARS, ReaderSession, ReaderUnavailable, browser_environment,
    failure_message, mcp_arguments, read_page, serve,
)
from vardnox.core.errors import PageUnavailable, TaskFailure
from vardnox.core.supervisor import execute


class UrlPolicyTests(unittest.TestCase):
    def test_page_url_normalisation(self):
        self.assertEqual(normalize_page_url("https://example.com"),
                         ("https://example.com/", "https://example.com"))
        self.assertEqual(normalize_page_url("HTTPS://Example.COM:443/a/b?x=1".split("?")[0]),
                         ("https://example.com/a/b", "https://example.com"))
        self.assertEqual(normalize_page_url("https://example.com:443/x/"),
                         ("https://example.com/x/", "https://example.com"))

    def test_rejected_addresses_never_reach_the_browser(self):
        cases = {
            "http://example.com/": "https_required",
            "ftp://example.com/": "https_required",
            "https://user:pass@example.com/": "credentials_not_allowed",
            "https://user@example.com/": "credentials_not_allowed",
            "https://example.com/?q=1": "query_not_allowed",
            "https://example.com/path?": "query_not_allowed",
            "https://example.com/#top": "fragment_not_allowed",
            "https://example.com:22/": "port_not_allowed",
            "https://example.com:0/": "port_not_allowed",
            "https://example.com:99999/": "port_not_allowed",
            "https://[::1]/": "invalid_url",
            "https://127.0.0.1/": "invalid_url",
            "https://localhost/": "invalid_url",
            "https://exa mple.com/": "invalid_url",
            "https://example.com\\@evil.test/": "invalid_url",
            "https://example.com/\nnext": "invalid_url",
            " https://example.com/": "invalid_url",
            "https:///": "invalid_url",
            "javascript:alert(1)": "https_required",
            "//example.com/": "https_required",
            "": "invalid_url",
            None: "invalid_url",
        }
        for raw, code in cases.items():
            with self.subTest(raw=raw):
                try:
                    normalize_page_url(raw)
                except PageUrlError as exc:
                    self.assertEqual(exc.code, code)
                else:
                    self.fail("accepted")

    def test_origins_are_bare_https_hosts(self):
        self.assertEqual(normalize_origin("https://example.com"), "https://example.com")
        self.assertEqual(normalize_origin("HTTPS://Example.com:443"), "https://example.com")
        self.assertEqual(normalize_origin("https://example.com:443"), "https://example.com")
        for bad in ("http://example.com", "https://example.com/", "https://example.com/path",
                    "https://example.com?x=1", "https://user@example.com", "https://[::1]",
                    "https://example.com:0", "https://example.com:8443", "ftp://example.com",
                    "example.com", 5):
            with self.subTest(bad=bad), self.assertRaises(PageUrlError):
                normalize_origin(bad)

    def test_failure_messages_are_fixed_chinese_text(self):
        for code in ("page_unreachable", "access_denied", "not_found", "login_required",
                     "empty_content", "navigation_timeout", "navigation_error",
                     "unsupported_redirect", "invalid_page", "browser_unavailable"):
            self.assertTrue(failure_message(code))
            self.assertNotIn("http", failure_message(code))
        self.assertEqual(failure_message("something_unknown"), failure_message("browser_unavailable"))


class RestrictedConfigTests(unittest.TestCase):
    def base(self, **extra):
        spec = {"enabled": True, "command": sys.executable, "mode": "slack_dm",
                "allowed_origins": ["https://example.com"], **extra}
        return {"browser": spec}

    def test_slack_dm_mode_requires_explicit_safe_settings(self):
        config = load_browser_config(self.base())
        self.assertEqual(config.mode, "slack_dm")
        self.assertEqual(config.allowed_origins, ("https://example.com",))
        broken = [
            (self.base(allowed_origins=[]), "at least one allowed origin"),
            (self.base(allowed_origins=["http://example.com"]), "allowed_origins"),
            (self.base(allowed_origins=["https://example.com/a"]), "allowed_origins"),
            (self.base(allowed_origins=["https://example.com", "https://example.com"]), "duplicates"),
            (self.base(headless=False), "headless"),
            (self.base(enabled=False), "enabled = true"),
            (self.base(args=["--save-session"]), "must not set"),
            (self.base(args=["--block-service-workers"]), "slack_dm mode"),
            ({"browser": {"enabled": True, "command": sys.executable,
                          "allowed_origins": ["https://example.com"]}}, "slack_dm"),
            (self.base(mode="readonly"), "mode"),
        ]
        for config, message in broken:
            with self.subTest(config=config, message=message), self.assertRaisesRegex(ValueError, message):
                load_browser_config(config)

    def test_browser_env_is_allowlisted_not_inherited(self):
        config = load_browser_config(self.base(env={"LD_LIBRARY_PATH": "/opt/sys/lib"}))
        fake = {"PATH": "/usr/bin", "VARDNOX_SLACK_BOT_TOKEN": "xoxb-secret",
                "OPENAI_API_KEY": "sk-secret", "HTTP_PROXY": "http://user:pw@proxy",
                "LD_LIBRARY_PATH": "/wrong"}
        with patch.dict(os.environ, fake, clear=True):
            env = browser_environment(config)
        self.assertNotIn("VARDNOX_SLACK_BOT_TOKEN", env)
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("HTTP_PROXY", env)
        self.assertEqual(env["LD_LIBRARY_PATH"], "/opt/sys/lib")
        self.assertEqual(env["PATH"], "/usr/bin")

    def test_r01_worker_home_is_not_a_browser_profile(self):
        parent = {"HOME": "/synthetic/worker", "OPENAI_API_KEY": "MODEL_MARKER",
                  "VARDNOX_SLACK_APP_TOKEN": "APP_MARKER", "HTTPS_PROXY": "PROXY_MARKER"}
        with patch.dict(os.environ, parent, clear=True):
            env = browser_environment(load_browser_config(self.base()))
            self.assertTrue(set(parent.values()).isdisjoint(env.values()))
            dedicated = {"HOME": "/synthetic/reader", "LD_LIBRARY_PATH": "/synthetic/libs"}
            env = browser_environment(load_browser_config(self.base(env=dedicated)))
            for key, value in dedicated.items():
                self.assertEqual(env.get(key), value)

    def test_r01_explicit_env_cannot_restore_credentials(self):
        forwarded = []
        for key in ("OPENAI_API_KEY", "VARDNOX_SLACK_BOT_TOKEN", "HTTPS_PROXY"):
            try:
                config = load_browser_config(self.base(env={key: "SYNTHETIC_SECRET"}))
            except ValueError:
                continue  # Rejecting unsafe settings at load time is also safe.
            if "SYNTHETIC_SECRET" in browser_environment(config).values():
                forwarded.append(key)
        self.assertEqual(forwarded, [])

    def test_mcp_arguments_pin_isolation_and_origins(self):
        config = load_browser_config(self.base())
        args = mcp_arguments(config)
        for flag in ("--headless", "--isolated", "--no-webmcp", "--block-service-workers",
                     "--allowed-origins", "https://example.com"):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index("--allowed-origins") + 1], "https://example.com")

    def test_reader_refuses_capability_drift_before_initialization(self):
        from vardnox.core.browser_reader import _handle, check_surface
        for method in ("initialize", "tools/list", "resources/list", "resources/templates/list", "resources/read"):
            with self.subTest(method=method):
                def unsafe(message, path):
                    response = _handle(message, path)
                    if message["method"] == method:
                        if method == "initialize":
                            response["result"]["capabilities"]["resources"] = {}
                        elif method == "tools/list":
                            response["result"]["tools"].append({"name": "other"})
                        else:
                            return {"result": {}}
                    return response
                with self.assertRaises(RuntimeError):
                    check_surface(unsafe, {"read_page"})

    def test_restricted_overrides_expose_only_read_page(self):
        config = load_browser_config(self.base())
        browser = Browser(config)
        overrides = dict(browser.restricted_overrides("/tmp/x/reader.sock"))
        prefix = "mcp_servers.vardnox_browser"
        self.assertEqual(overrides[f"{prefix}.enabled_tools"], '["read_page"]')
        self.assertEqual(overrides[f"{prefix}.command"], json.dumps(sys.executable))
        self.assertIn("browser_reader.py", overrides[f"{prefix}.args"])
        self.assertIn("serve", overrides[f"{prefix}.args"])
        # Standard full-mode overrides are never used in restricted mode.
        self.assertEqual(browser.codex_overrides(Path("/tmp")), [])


class ReaderTests(unittest.TestCase):
    """Invoke read_page against a scripted fake MCP server process."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.capture = self.root / "mcp.json"
        self.server = self.root / "mcp-stub"
        self.write_stub()
        self.config = load_browser_config({
            "browser": {"enabled": True, "command": str(self.server), "mode": "slack_dm",
                        "allowed_origins": ["https://example.com"],
                        "navigation_timeout_seconds": 5, "idle_timeout_seconds": 30,
                        "env": {"LD_LIBRARY_PATH": "/opt/sys/lib"}}})

    def write_stub(self, navigate=None, snapshot=None, *, later=None, delay=0):
        self.server.write_text(f"""#!{sys.executable}
import json, os, sys, pathlib, time
first_snapshot = None
args = sys.argv[1:]
if "--version" in args:
    print("Playwright MCP 0.0.88"); sys.exit(0)
if "--help" in args:
    print("--headless --isolated --timeout-navigation --idle-timeout --no-webmcp "
          "--block-service-workers --output-dir --allowed-origins"); sys.exit(0)
pathlib.Path({str(self.capture)!r}).write_text(json.dumps(dict(
    argv=args, env={{k: os.environ.get(k) for k in ("VARDNOX_SLACK_BOT_TOKEN", "OPENAI_API_KEY", "LD_LIBRARY_PATH", "HOME")}})))
def reply(i, result):
    print(json.dumps({{"jsonrpc": "2.0", "id": i, "result": result}}), flush=True)
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        reply(msg["id"], {{"protocolVersion": "2025-06-18", "capabilities": {{}}, "serverInfo": {{}}}})
    elif method == "tools/call":
        name = msg["params"]["name"]
        if name == "browser_navigate":
            reply(msg["id"], {navigate!r})
        elif name == "browser_snapshot":
            now = time.monotonic()
            if first_snapshot is None:
                first_snapshot = now
            elif {later is not None!r} and now - first_snapshot >= {delay!r}:
                reply(msg["id"], {later!r})
                continue
            reply(msg["id"], {snapshot!r})
        else:
            reply(msg["id"], {{"content": [{{"type": "text", "text": "ok"}}], "isError": False}})
""")
        self.server.chmod(0o700)

    @staticmethod
    def status_line(http):
        if not http:
            return ""
        reason = {401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
                  410: "Gone", 500: "Internal Server Error"}.get(http, "Status")
        return f"- HTTP status: {http} {reason}\n"

    def text(self, body, title="Example Domain", url="https://example.com/", http=None):
        extra = self.status_line(http)
        return {"content": [{"type": "text", "text":
                f"### Page\n- Page URL: {url}\n- Page Title: {title}\n{extra}"}], "isError": False}

    def navigate_ok(self, title="Example Domain", url="https://example.com/"):
        return self.text("", title=title, url=url)

    def snapshot_text(self, body="- paragraph [ref=e7]: 核验码 K7Q2，剩余座位 37 [ref=e8]\n"
                              "  - link \"More\" [ref=e9]:\n    - /url: https://evil.test/",
                      title="Example Domain", url="https://example.com/", http=None):
        extra = self.status_line(http)
        return {"content": [{"type": "text", "text":
                f"### Page\n- Page URL: {url}\n- Page Title: {title}\n{extra}"
                f"### Snapshot r1\n```yaml\n{body}\n```"}], "isError": False}

    def test_successful_read_returns_structured_credential(self):
        self.write_stub(navigate=self.navigate_ok(), snapshot=self.snapshot_text())
        with patch.dict(os.environ, VARDNOX_SLACK_BOT_TOKEN="xoxb-secret", OPENAI_API_KEY="sk-secret"):
            result = read_page("https://example.com/", config=self.config, timeout=5)
        self.assertTrue(result["ok"])
        self.assertEqual(result["category"], "read")
        self.assertEqual(result["origin"], "https://example.com")
        self.assertEqual(result["url"], "https://example.com/")
        self.assertEqual(result["title"], "Example Domain")
        self.assertIn("核验码 K7Q2，剩余座位 37", result["content"])
        # Link targets are not visible text and must not reach the model.
        self.assertNotIn("https://evil.test", result["content"])
        self.assertFalse(result["truncated"])
        self.assertRegex(result["read_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        observed = json.loads(self.capture.read_text())
        self.assertEqual(observed["env"]["VARDNOX_SLACK_BOT_TOKEN"], None)
        self.assertEqual(observed["env"]["OPENAI_API_KEY"], None)
        self.assertEqual(observed["env"]["LD_LIBRARY_PATH"], "/opt/sys/lib")
        self.assertIn("--no-webmcp", observed["argv"])
        self.assertIn("--block-service-workers", observed["argv"])
        self.assertEqual(observed["argv"][observed["argv"].index("--allowed-origins") + 1],
                         "https://example.com")
        self.assertNotIn("xoxb-secret", "\n".join(observed["argv"]))

    def test_redirect_outside_approved_origin_is_rejected(self):
        self.write_stub(navigate=self.navigate_ok(url="https://other.test/"),
                        snapshot=self.snapshot_text(url="https://other.test/"))
        with self.assertRaises(ReaderUnavailable) as caught:
            read_page("https://example.com/", config=self.config, timeout=5)
        self.assertEqual(caught.exception.code, "unsupported_redirect")

    def test_redirect_inside_origin_is_accepted(self):
        self.write_stub(navigate=self.navigate_ok(url="https://example.com/home"),
                        snapshot=self.snapshot_text(url="https://example.com/home"))
        result = read_page("https://example.com/", config=self.config, timeout=5)
        self.assertEqual(result["url"], "https://example.com/home")

    def test_r03_cross_origin_snapshot_after_valid_navigation_is_rejected(self):
        self.write_stub(self.navigate_ok(), self.snapshot_text(url="https://other.test/"))
        with self.assertRaises(ReaderUnavailable) as caught:
            read_page("https://example.com/", config=self.config, timeout=5)
        self.assertEqual(caught.exception.code, "unsupported_redirect")

    def test_r03_transient_visit_to_another_allowed_origin_is_rejected(self):
        config = load_browser_config({"browser": {
            "enabled": True, "mode": "slack_dm", "command": str(self.server),
            "allowed_origins": ["https://example.com", "https://other.test"]}})
        self.write_stub(self.navigate_ok(), self.snapshot_text(url="https://other.test/"),
                        later=self.snapshot_text())
        with self.assertRaises(ReaderUnavailable) as caught:
            read_page("https://example.com/", config=config, timeout=5)
        self.assertEqual(caught.exception.code, "unsupported_redirect")

    def test_r03_later_poll_cannot_switch_to_another_origin(self):
        self.write_stub(self.navigate_ok(), self.snapshot_text(body="- paragraph: Loading"),
                        later=self.snapshot_text(url="https://other.test/"))
        with self.assertRaises(ReaderUnavailable) as caught:
            read_page("https://example.com/", config=self.config, timeout=5)
        self.assertEqual(caught.exception.code, "unsupported_redirect")

    def test_r03_same_origin_late_redirect_uses_the_final_snapshot(self):
        final = self.snapshot_text(body="- paragraph: This is the final document.",
                                   title="Final", url="https://example.com/final")
        self.write_stub(self.navigate_ok(), self.snapshot_text(body="- paragraph: Loading"),
                        later=final)
        record = read_page("https://example.com/", config=self.config, timeout=5)
        self.assertEqual((record["url"], record["title"], record["content"]),
                         ("https://example.com/final", "Final", "This is the final document."))

    def test_r04_long_loading_placeholder_is_not_the_dynamic_answer(self):
        loading = self.snapshot_text(body="- paragraph: Please wait, content is still loading.")
        ready = self.snapshot_text(body="- paragraph: Current seats remaining: 37")
        self.write_stub(self.navigate_ok(), loading, later=ready, delay=1)
        record = read_page("https://example.com/", config=self.config, timeout=6)
        self.assertIn("seats remaining: 37", record["content"])
        self.assertNotIn("loading", record["content"])

    def test_r04_loading_only_page_never_becomes_a_success(self):
        loading = self.snapshot_text(body="- paragraph: Please wait, content is still loading.")
        self.write_stub(self.navigate_ok(), loading)
        with self.assertRaises(ReaderUnavailable) as caught:
            read_page("https://example.com/", config=self.config, timeout=7)
        self.assertEqual(caught.exception.code, "empty_content")

    def test_http_error_pages_are_not_treated_as_content(self):
        for status, code in ((403, "access_denied"), (401, "access_denied"), (404, "not_found"),
                             (410, "not_found"), (500, "navigation_error")):
            with self.subTest(status=status):
                self.write_stub(navigate=self.navigate_ok(),
                                snapshot=self.snapshot_text(http=status))
                with self.assertRaises(ReaderUnavailable) as caught:
                    read_page("https://example.com/", config=self.config, timeout=5)
                self.assertEqual(caught.exception.code, code)

    def test_browser_error_results_map_to_fixed_categories(self):
        for message, code in (("net::ERR_NAME_NOT_RESOLVED at https://example.com", "page_unreachable"),
                              ("Timeout 5000ms exceeded navigating", "navigation_timeout"),
                              ("net::ERR_CERT_AUTHORITY_INVALID", "page_unreachable"),
                              ("something odd", "navigation_error")):
            with self.subTest(message=message):
                self.write_stub(navigate={"content": [{"type": "text", "text":
                                f"### Error\nError: {message}"}], "isError": True},
                                snapshot=self.snapshot_text())
                with self.assertRaises(ReaderUnavailable) as caught:
                    read_page("https://example.com/", config=self.config, timeout=5)
                self.assertEqual(caught.exception.code, code)

    def test_login_wall_and_empty_content_are_unavailable(self):
        self.write_stub(navigate=self.navigate_ok(),
                        snapshot=self.snapshot_text(body="- paragraph: Please sign in to continue"))
        with self.assertRaises(ReaderUnavailable) as caught:
            read_page("https://example.com/", config=self.config, timeout=5)
        self.assertEqual(caught.exception.code, "login_required")
        self.write_stub(navigate=self.navigate_ok(), snapshot=self.snapshot_text(body="- link [ref=e1]:"))
        with self.assertRaises(ReaderUnavailable) as caught:
            read_page("https://example.com/", config=self.config, timeout=5)
        self.assertEqual(caught.exception.code, "empty_content")

    def test_long_content_is_truncated_and_marked(self):
        body = "\n".join(f"- paragraph [ref=e{i}]: 段落内容第 {i} 行 " + "x" * 20 for i in range(1500))
        self.write_stub(navigate=self.navigate_ok(), snapshot=self.snapshot_text(body=body))
        result = read_page("https://example.com/", config=self.config, timeout=5)
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["content"]), MAX_CONTENT_CHARS + 40)
        self.assertTrue(result["content"].endswith("[content truncated]"))

    def test_missing_mcp_binary_is_unavailable(self):
        config = load_browser_config({
            "browser": {"enabled": True, "command": str(self.server), "mode": "slack_dm",
                        "allowed_origins": ["https://example.com"]}})
        self.server.unlink()  # Deleted after preflight, before the task runs.
        with self.assertRaises(ReaderUnavailable) as caught:
            read_page("https://example.com/", config=config, timeout=5)
        self.assertEqual(caught.exception.code, "browser_unavailable")

    def test_unapproved_url_is_refused_before_starting_a_browser(self):
        with self.assertRaises(ReaderUnavailable) as caught:
            read_page("https://other.test/", config=self.config, timeout=5)
        self.assertEqual(caught.exception.code, "invalid_page")
        self.assertFalse(self.capture.exists())


class ReaderSessionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.config = load_browser_config({
            "browser": {"enabled": True, "command": sys.executable, "mode": "slack_dm",
                        "allowed_origins": ["https://example.com"]}})

    def test_session_reads_once_and_reuses_cache_and_socket_is_private(self):
        session = ReaderSession("https://example.com/", self.config, 5)
        calls = []
        outcome = {"ok": True, "category": "read", "url": "https://example.com/",
                   "origin": "https://example.com", "title": "T", "content": "C",
                   "read_at": "2026-12-28T00:00:00Z", "truncated": False}

        def fake_read(url, *, config, timeout):
            calls.append((url, timeout))
            return outcome

        with patch("vardnox.core.browser_reader.read_page", side_effect=fake_read):
            path = session.attach(self.root)
            self.assertEqual(path, str(self.root / "reader.sock"))
            self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
            self.assertEqual(session.read(), outcome)
            self.assertEqual(session.read(), outcome)
            self.assertEqual(len(calls), 1)
            session.close()
        self.assertEqual(session.calls, 2)
        self.assertFalse(Path(path).exists())

    def test_long_task_directory_binds_through_short_symlink_but_socket_stays_managed(self):
        session = ReaderSession("https://example.com/", self.config, 5)
        outcome = {"ok": True, "category": "read", "url": "https://example.com/",
                   "origin": "https://example.com", "title": "T", "content": "C",
                   "read_at": "2026-12-28T00:00:00Z", "truncated": False}
        long_dir = self.root / ("a" * 60) / ("b" * 40)
        long_dir.mkdir(parents=True)
        with patch("vardnox.core.browser_reader.read_page", return_value=outcome):
            path = session.attach(long_dir)
            link = Path(path).parent
            try:
                self.assertNotEqual(path, str(long_dir / "reader.sock"))
                self.assertLessEqual(len(path.encode("utf-8")), 100)
                self.assertTrue(link.is_symlink())
                socket_file = long_dir / "reader.sock"
                self.assertTrue(stat.S_ISSOCK(os.stat(socket_file).st_mode))
                self.assertEqual(oct(os.stat(socket_file).st_mode & 0o777), "0o600")
                self.assertEqual((long_dir / "reader-link.txt").read_text(), str(link))
                self.assertEqual(session.read(), outcome)
            finally:
                session.close()
        self.assertFalse((long_dir / "reader.sock").exists())
        self.assertFalse((long_dir / "reader-link.txt").exists())
        self.assertFalse(link.is_symlink())

    def test_session_caches_failure_without_retrying(self):
        session = ReaderSession("https://example.com/", self.config, 5)
        calls = []

        def fake_read(url, *, config, timeout):
            calls.append(url)
            raise ReaderUnavailable("access_denied")

        with patch("vardnox.core.browser_reader.read_page", side_effect=fake_read):
            session.attach(self.root)
            first = session.read()
            second = session.read()
            session.close()
        self.assertEqual(first, {"ok": False, "error": "access_denied"})
        self.assertEqual(second, first)
        self.assertEqual(len(calls), 1)

    def test_mcp_serve_exposes_only_read_page_and_forwards_to_socket(self):
        session = ReaderSession("https://example.com/", self.config, 5)
        outcome = {"ok": True, "category": "read", "url": "https://example.com/",
                   "origin": "https://example.com", "title": "Example Domain",
                   "content": "页面正文", "read_at": "2026-12-28T00:00:00Z", "truncated": False}
        with patch("vardnox.core.browser_reader.read_page", return_value=outcome):
            path = session.attach(self.root)
            try:
                script = Path(__file__).with_name("mcp_client_probe.py")
                result = subprocess.run(
                    [sys.executable, str(script),
                     str(Path(__file__).resolve().parents[1] / "vardnox/core/browser_reader.py"), path],
                    capture_output=True, text=True, timeout=20)
            finally:
                session.close()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        report = json.loads(result.stdout)
        self.assertEqual(report["tools"], ["read_page"])
        self.assertEqual(report["schema"]["properties"], {})
        self.assertFalse(report["schema"]["additionalProperties"])
        self.assertIn("Title: Example Domain", report["text"])
        self.assertIn("页面正文", report["text"])
        self.assertIn("URL: https://example.com/", report["text"])
        self.assertFalse(report["tool_is_error"])
        self.assertTrue(report["unknown_rejected"])
        self.assertTrue(report["arguments_rejected"])


if __name__ == "__main__":
    unittest.main()
