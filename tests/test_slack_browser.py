"""Cross-module behaviour for Slack DM browsing requests (offline, no model calls)."""

import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vardnox import slack
from vardnox.core.browser import Browser, session_slot
from vardnox.core.errors import TaskFailure
from vardnox.core.gateway import cli
from vardnox.core.state import State
from vardnox.editions import load_harness
from vardnox.home import initialize

SLACK = """[slack]
enabled = true
app_id = "A1"
team_id = "T1"
user_id = "U1"
"""

BROWSER_ON = """
[browser]
enabled = true
mode = "slack_dm"
allowed_origins = ["https://example.com"]
command = "{command}"
navigation_timeout_seconds = 10
idle_timeout_seconds = 60
"""


def request(event_id="Ev123", **fields):
    payload = {
        "type": "event_callback", "team_id": "T1", "api_app_id": "A1", "event_id": event_id,
        "event": {"type": "message", "user": "U1", "channel": "D1", "channel_type": "im",
                  "ts": "100.001", "text": "你好", **fields},
    }
    return SimpleNamespace(type="events_api", envelope_id="envelope", payload=payload)


class SlackBrowserTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        initialize(self.home)
        self.path = self.home / "config.toml"
        self.mcp_marker = self.root / "mcp.json"
        self.nav_log = self.root / "navigations.txt"
        self.codex_capture = self.root / "codex.json"
        self.tools_file = self.root / "tools.txt"
        self.mcp = self.root / "mcp-stub"
        self.codex = self.root / "codex"
        self.write_mcp()
        self.write_codex()
        self.path.write_text(self.base_config())
        self.state = State(self.home)
        self.addCleanup(self.state.db.close)
        slack._prepare(self.state)
        self.bridge = slack.Bridge(self.home, self.load_slack(), "B1")
        self.socket = Mock()
        self.web = Mock()
        self.web.chat_postMessage.return_value = {"ok": True, "ts": "200.000001", "channel": "D1"}

    def load_slack(self):
        return slack.load_slack_config(tomllib.loads(self.path.read_text()))

    def base_config(self, *, browser=True, command=None, origins='["https://example.com"]'):
        text = ("execution_enabled = true\ntimeout_seconds = 20\n[harness]\nname = \"codex\"\n"
                f"executable = {json.dumps(str(self.codex))}\n" + SLACK)
        if browser:
            text += BROWSER_ON.format(command=command or str(self.mcp)).replace(
                '["https://example.com"]', origins)
        return text + "[policy]\ndaily_call_limit = 10\nfailure_threshold = 3\n"

    def write_mcp(self, nav_ok=True, nav_error="### Error\nError: net::ERR_NAME_NOT_RESOLVED",
                  *, fault=None):
        self.mcp.write_text(f'''#!{sys.executable}
import json, os, pathlib, sys, time
args = sys.argv[1:]
fault = {fault!r}
if "--version" in args:
    if fault == "probe_timeout":
        time.sleep(5)
    print("Playwright MCP 0.0.88"); sys.exit(0)
if "--help" in args:
    print("--headless --isolated --timeout-navigation --idle-timeout --no-webmcp "
          "--block-service-workers --output-dir --allowed-origins"); sys.exit(0)
pathlib.Path({str(self.mcp_marker)!r}).write_text(json.dumps(dict(argv=args, env={{k: os.environ.get(k) for k in
    ("VARDNOX_SLACK_BOT_TOKEN", "VARDNOX_TEST_KEY", "PATH", "HOME")}})))
def reply(i, result):
    print(json.dumps({{"jsonrpc": "2.0", "id": i, "result": result}}), flush=True)
def page(body):
    text = ("### Page\\n- Page URL: https://example.com/\\n- Page Title: Example Domain\\n"
            "### Snapshot r1\\n```yaml\\n" + body + "\\n```")
    return {{"content": [{{"type": "text", "text": text}}], "isError": False}}
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    params = msg.get("params") or {{}}
    if method == "initialize":
        if fault == "exit":
            sys.exit(9)
        if fault == "block":
            root = pathlib.Path(__file__).parent
            (root / "reading").write_text(str(os.getpid()))
            deadline = time.monotonic() + 8
            while not (root / "release").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            sys.exit(9)
        reply(msg["id"], {{"protocolVersion": "2025-06-18", "capabilities": {{"tools": {{}}}}}})
    elif method == "tools/list":
        reply(msg["id"], {{"tools": [{{"name": n}} for n in ("browser_navigate", "browser_snapshot", "browser_click")]}})
    elif method == "tools/call":
        if params.get("name") == "browser_navigate":
            with pathlib.Path({str(self.nav_log)!r}).open("a") as log:
                log.write(params["arguments"]["url"] + "\\n")
            if not {nav_ok!r}:
                reply(msg["id"], {{"content": [{{"type": "text", "text": {nav_error!r}}}], "isError": True}})
            else:
                reply(msg["id"], page("- paragraph: loading"))
        else:
            reply(msg["id"], page("- paragraph [ref=e7]: 核验码 AB12CD，剩余座位 37"))
''')
        self.mcp.chmod(0o700)

    def write_codex(self, mode="call_tool"):
        """Fake Codex: plain chat unless a browser MCP was injected for this call."""
        self.codex.write_text(f'''#!{sys.executable}
import json, pathlib, subprocess, sys, tomllib
args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli offline"); sys.exit(0)
if args == ["exec", "--help"]:
    print("--ephemeral --sandbox --skip-git-repo-check --output-last-message --config"); sys.exit(0)
overrides = [args[i + 1] for i, arg in enumerate(args) if arg == "-c"]
parsed = tomllib.loads("\\n".join(overrides)) if overrides else {{}}
server = parsed.get("mcp_servers", {{}}).get("vardnox_browser")
if args[:3] == ["mcp", "list", "--json"]:
    print(json.dumps([dict(name="vardnox_browser", enabled=True, transport=dict(
        type="stdio", command=server["command"], args=server["args"], env=None, env_vars=[], cwd=None))]))
    sys.exit(0)
prompt = sys.stdin.read()
pathlib.Path({str(self.codex_capture)!r}).write_text(json.dumps(dict(
    argv=args, prompt=prompt, server=server)))
reply = "普通聊天回复"
if server:
    proc = subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    def call(i, method, params):
        proc.stdin.write(json.dumps(dict(jsonrpc="2.0", id=i, method=method, params=params)) + "\\n")
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())
    call(1, "initialize", {{"protocolVersion": "2025-06-18", "capabilities": {{}}, "clientInfo": {{"name": "codex", "version": "1"}}}})
    names = [t["name"] for t in call(2, "tools/list", {{}})["result"]["tools"]]
    pathlib.Path({str(self.tools_file)!r}).write_text("\\n".join(names))
    if {mode!r} == "call_tool":
        out = call(3, "tools/call", {{"name": "read_page", "arguments": {{}}}})["result"]
        text = "\\n".join(c.get("text", "") for c in out.get("content", []))
        call(4, "tools/call", {{"name": "read_page", "arguments": {{}}}})
        reply = ("读不到。" + text) if out.get("isError") else ("网页内容：" + text)
    elif {mode!r} == "no_tool":
        reply = "我猜这个页面是 Example Domain，核验码猜测为 000000。"
    proc.stdin.close(); proc.wait(timeout=5)
pathlib.Path(args[args.index("--output-last-message") + 1]).write_text(reply)
''')
        self.codex.chmod(0o700)

    def call(self, *args, env=None):
        with redirect_stdout(io.StringIO()) as out:
            if env:
                with patch.dict(os.environ, env):
                    cli(load_harness, ["--home", str(self.home), *args])
            else:
                cli(load_harness, ["--home", str(self.home), *args])
        return out.getvalue().strip()

    def tick(self, **env):
        self.call("work", "--execute", "--once", env=env or None)

    def task(self, key=1):
        return json.loads(self.call("status", str(key)))

    def send(self, text, event_id="Ev1", **fields):
        self.bridge.receive(self.socket, request(event_id, text=text, **fields))

    def attempts(self, task_id):
        return self.state.db.execute(
            "SELECT count(*) FROM call_attempts WHERE task_id=?", (task_id,)).fetchone()[0]

    def test_r02_missing_runtime_does_not_route_sensitive_request_as_chat(self):
        self.mcp.unlink()
        self.send("浏览 https://example.com/?key=PRIVATE_MARKER")
        self.assertNotIn("PRIVATE_MARKER", self.task()["task"])
        self.assertEqual(self.task()["status"], "cancelled")
        self.bridge.deliver_one(self.state, self.web)
        self.assertEqual(self.web.chat_postMessage.call_args.kwargs["text"],
                         "Task #1 · cancelled\n" + slack.browser_notice("query_not_allowed"))
        self.write_mcp()
        self.tick()
        self.assertEqual(self.attempts(1), 0)
        self.assertFalse(self.codex_capture.exists())

    def _assert_browser_outage_is_local(self):
        self.send("普通聊天", "Ev2")
        with redirect_stderr(io.StringIO()):
            self.tick()
        self.assertEqual(self.task()["status"], "cancelled")
        self.assertEqual(self.task()["error_code"], "browser_unavailable")
        self.assertEqual(self.attempts(1), 0)
        self.assertFalse(self.codex_capture.exists())
        self.tick()
        self.assertEqual(self.task(2)["status"], "succeeded")
        self.assertEqual(self.attempts(2), 1)
        self.assertIsNone(json.loads(self.codex_capture.read_text())["server"])
        self.assertFalse(self.nav_log.exists())
        self.write_mcp()
        self.tick()
        self.assertEqual(self.attempts(1), 0)

    def test_r02_cold_start_with_missing_command_keeps_chat_working(self):
        self.send("浏览 https://example.com/")
        self.mcp.unlink()
        self._assert_browser_outage_is_local()

    def test_r02_valid_request_received_during_outage_keeps_its_binding(self):
        self.mcp.unlink()
        self.send("浏览 https://example.com/")
        self.assertTrue(self.state.is_browser_task(1))
        self._assert_browser_outage_is_local()

    def test_r02_non_executable_command_keeps_chat_working(self):
        self.send("浏览 https://example.com/")
        self.mcp.chmod(0o600)
        self._assert_browser_outage_is_local()

    def test_r02_probe_timeout_keeps_chat_working(self):
        self.send("浏览 https://example.com/")
        self.write_mcp(fault="probe_timeout")
        with patch("vardnox.core.browser._PROBE_TIMEOUT_SECONDS", 0.5):
            self._assert_browser_outage_is_local()

    def _assert_invalid_browser_config_never_routes_browsing_as_chat(self, broken_config):
        self.path.write_text(broken_config)
        self.send("浏览 https://example.com/?key=PRIVATE_MARKER")
        row = self.task(1)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["task"], "[浏览请求未执行：query_not_allowed]")
        self.assertNotIn("PRIVATE_MARKER", "\n".join(self.state.db.iterdump()))
        self.bridge.deliver_one(self.state, self.web)
        self.assertEqual(self.web.chat_postMessage.call_args.kwargs["text"],
                         "Task #1 · cancelled\n" + slack.browser_notice("query_not_allowed"))
        # Repairing the configuration must not replay the stored request as chat.
        self.path.write_text(self.base_config())
        self.tick()
        self.assertEqual(self.attempts(1), 0)
        self.assertFalse(self.codex_capture.exists())
        self.send("普通聊天", "Ev2")
        self.tick()
        self.assertEqual(self.task(2)["status"], "succeeded")
        self.assertEqual(self.attempts(2), 1)

    def test_r02_string_enabled_still_rejects_sensitive_browsing_request(self):
        broken = self.base_config().replace('[browser]\nenabled = true',
                                            '[browser]\nenabled = "true"')
        self._assert_invalid_browser_config_never_routes_browsing_as_chat(broken)

    def test_r02_missing_enabled_still_rejects_sensitive_browsing_request(self):
        broken = self.base_config().replace('[browser]\nenabled = true\n', '[browser]\n')
        self._assert_invalid_browser_config_never_routes_browsing_as_chat(broken)

    def test_r02_invalid_config_cancels_valid_approved_request_without_charge(self):
        broken = self.base_config().replace('[browser]\nenabled = true\n', '[browser]\n')
        self.path.write_text(broken)
        self.send("浏览 https://example.com/ 概括")
        row = self.task(1)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["task"], "[浏览请求未执行：browser_unavailable]")
        self.path.write_text(self.base_config())
        self.tick()
        self.assertEqual(self.attempts(1), 0)
        self.assertFalse(self.codex_capture.exists())
        self.bridge.deliver_one(self.state, self.web)
        self.assertEqual(self.web.chat_postMessage.call_args.kwargs["text"],
                         "Task #1 · cancelled\n" + slack.browser_notice("browser_unavailable"))

    def test_r05_previous_call_record_is_rejected_even_for_the_same_url(self):
        self._assert_replay_rejected("https://example.com/")

    def test_r05_previous_call_record_is_rejected_for_another_path(self):
        self._assert_replay_rejected("https://example.com/second")

    def _assert_replay_rejected(self, second_url):
        # Capture the actual worker-side record, not a model-supplied imitation.
        harness = load_harness(tomllib.loads(self.path.read_text()))
        real_run = harness.run
        previous = {}

        def run(*args, **kwargs):
            binding = kwargs["browser_task"]
            if previous:
                binding["record"] = previous.copy()
                return "STALE_ANSWER"
            result = real_run(*args, **kwargs)
            previous.update(binding["record"])
            return result

        with patch.object(harness, "run", side_effect=run):
            from vardnox.core.scheduler import work
            for index, url in enumerate(("https://example.com/", second_url), 1):
                self.send(f"浏览 {url}", f"Ev{index}")
                with redirect_stderr(io.StringIO()):
                    try:
                        work(self.home, self.state, lambda config: harness, once=True)
                    except TaskFailure as exc:
                        self.assertEqual((index, exc.code), (2, "browser_record"))
                if index == 1:
                    self.assertEqual(self.task()["status"], "succeeded")
                    self.assertTrue(previous["ok"])
        row = self.task(2)
        self.assertEqual((row["status"], row["error_code"], row["result"]),
                         ("failed", "browser_record", None))
        self.assertEqual((self.attempts(1), self.attempts(2)), (1, 1))
        self.assertIsNone(self.state.db.execute(
            "SELECT browser_outcome FROM browser_tasks WHERE task_id=2").fetchone()[0])

    def test_r06_mcp_exit_after_reservation_is_a_counted_failure(self):
        self.write_mcp(fault="exit")
        self.send("浏览 https://example.com/")
        with redirect_stderr(io.StringIO()):
            try:
                self.tick()
            except TaskFailure as exc:
                self.assertEqual(exc.code, "browser_runtime")
        self.assertTrue(self.mcp_marker.exists())
        self.assertEqual(self.attempts(1), 1)
        row = self.task()
        self.assertEqual((row["status"], row["error_code"], row["result"]),
                         ("failed", "browser_runtime", None))
        self.assertEqual(self.state.db.execute(
            "SELECT failure_count FROM policy_state").fetchone()[0], 1)
        self.bridge.deliver_one(self.state, self.web)
        self.bridge.deliver_one(self.state, self.web)
        self.assertEqual(self.web.chat_postMessage.call_args.kwargs["text"], "Task #1 · failed")

    def test_r07_timeout_reaps_inflight_mcp_before_slot_reuse(self):
        self.path.write_text(self.base_config().replace("timeout_seconds = 20", "timeout_seconds = 2"))
        self.write_mcp(fault="block")
        self.send("浏览 https://example.com/")
        marker = self.root / "reading"
        try:
            with redirect_stderr(io.StringIO()), self.assertRaises(TaskFailure) as caught:
                self.tick()
            self.assertTrue(marker.exists(), "timeout occurred before MCP initialization")
            self.assertEqual(caught.exception.code, "timeout")
            self.assertEqual((self.task()["status"], self.attempts(1)), ("failed", 1))
            args = json.loads(self.mcp_marker.read_text())["argv"]
            output = Path(args[args.index("--output-dir") + 1])
            with session_slot(self.home, 1):
                with self.assertRaises(ProcessLookupError, msg="old MCP alive after slot release"):
                    os.kill(int(marker.read_text()), 0)
                self.assertFalse(output.exists())
        finally:
            # Unblock even on a failing build. Never signal another process to terminate.
            (self.root / "release").touch()
            if marker.exists():
                pid = int(marker.read_text())
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.02)

    def test_r08_untitled_page_keeps_provenance_before_long_summary(self):
        row = dict(task_id=1, status="succeeded", channel="D1", browser_outcome="read",
                   final_url="https://example.com/final", read_at="2026-12-28T00:00:00Z",
                   title="", result="SUMMARY " + "长" * 5000)
        reply = slack._reply(row)
        self.assertLessEqual(len(reply), 4000)
        self.assertIn("SUMMARY", reply)
        header = reply.split("SUMMARY")[0]
        self.assertIn(row["final_url"], header)
        self.assertIn(row["read_at"], header)

    def test_r10_disable_browser_cancels_queued_grants_and_preserves_chat(self):
        self.send("first chat")
        self.tick()
        self.send("浏览 https://example.com/", "Ev2")
        self.send("second chat", "Ev3")
        config = self.base_config().replace('[browser]\nenabled = true', '[browser]\nenabled = false')
        config = "\n".join(line for line in config.splitlines()
                           if not line.startswith(("mode =", "allowed_origins =")))
        self.path.write_text(config)
        self.call("check")
        self.tick()
        self.tick()
        self.assertEqual([self.task(i)["status"] for i in (1, 2, 3)],
                         ["succeeded", "cancelled", "succeeded"])
        self.assertEqual([self.attempts(i) for i in (1, 2, 3)], [1, 0, 1])
        self.assertEqual(self.task(2)["error_code"], "browser_denied")
        self.assertIsNone(json.loads(self.codex_capture.read_text())["server"])
        self.assertFalse(self.mcp_marker.exists())
        self.assertEqual(self.state.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_r11_manual_resume_does_not_bypass_budget_or_start_preflight(self):
        self.path.write_text(self.base_config().replace("daily_call_limit = 10", "daily_call_limit = 1"))
        self.send("普通聊天")
        self.send("浏览 https://example.com/", "Ev2")
        with redirect_stderr(io.StringIO()), patch.object(Browser, "check") as check:
            self.tick()
            self.assertEqual(self.task()["status"], "succeeded")
            check.reset_mock()
            self.tick()
            self.call("policy", "resume")
            self.tick()
            check.assert_not_called()
        self.assertEqual(self.task(2)["status"], "queued")
        self.assertEqual((self.attempts(1), self.attempts(2)), (1, 0))
        self.assertFalse(self.mcp_marker.exists())

    # ---- ingress -------------------------------------------------------

    def test_approved_dm_is_bound_and_other_text_is_ordinary_chat(self):
        self.send("浏览 https://example.com/ 用中文概括这个网页")
        row = self.task(1)
        self.assertEqual(row["status"], "queued")
        self.assertEqual(row["task"], "浏览 https://example.com/ 用中文概括这个网页")
        record = self.state.db.execute("SELECT * FROM browser_tasks WHERE task_id=1").fetchone()
        self.assertEqual(record["browser_url"], "https://example.com/")
        self.assertEqual(self.state.browser_binding(1, tomllib.loads(self.path.read_text())),
                         ("https://example.com/", "https://example.com"))
        self.send("帮我看看这个网页 https://example.com/", "Ev2")
        self.assertEqual(self.task(2)["status"], "queued")
        self.assertEqual(self.state.db.execute(
            "SELECT count(*) FROM browser_tasks WHERE task_id=2").fetchone()[0], 0)
        self.send("浏览", "Ev3")
        self.assertEqual(self.task(3)["status"], "cancelled")
        self.assertEqual(self.task(3)["task"], "[浏览请求未执行：invalid_url]")

    def test_slack_wrapped_links_and_label_mismatch(self):
        self.send("浏览 <https://example.com/> 概括", "Ev1")
        self.send("浏览 <https://example.com/a|完全不同的显示文字> 概括", "Ev2")
        self.send("浏览 <https://example.com/a&gt;b> 概括", "Ev3")
        config = tomllib.loads(self.path.read_text())
        self.assertEqual(self.state.browser_binding(1, config)[0], "https://example.com/")
        self.assertEqual(self.state.browser_binding(2, config)[0], "https://example.com/a")
        # Escaped target decodes to https://example.com/a>b which has no query/fragment;
        # it is a distinct host path candidate but must still be a valid plain URL.
        # A label that differs from the target never changes the bound address.
        self.assertNotEqual(self.task(2)["task"], "[浏览请求未执行：invalid_url]")

    def test_rejected_requests_are_sanitised_cancelled_and_notice_is_fixed(self):
        cases = [
            ("浏览 http://example.com/", "https_required"),
            ("浏览 https://example.com/?secret=1", "query_not_allowed"),
            ("浏览 https://example.com/#part", "fragment_not_allowed"),
            ("浏览 https://user:pw@example.com/", "credentials_not_allowed"),
            ("浏览 https://example.com:25/", "port_not_allowed"),
            ("浏览 https://example.com/ https://example.com/b", "multiple_links"),
            ("浏览 <https://example.com/> <https://example.com/b>", "multiple_links"),
            ("浏览 https://other.test/", "origin_not_allowed"),
            ("浏览 not-a-url", "invalid_url"),
        ]
        for index, (text, code) in enumerate(cases, 1):
            self.send(text, f"Ev{index}")
            row = self.task(index)
            self.assertEqual(row["status"], "cancelled", text)
            self.assertEqual(row["task"], f"[浏览请求未执行：{code}]")
            self.assertEqual(row["result"], None)
            self.bridge.deliver_one(self.state, self.web)
            reply = self.web.chat_postMessage.call_args.kwargs["text"]
            self.assertEqual(reply, f"Task #{index} · cancelled\n{slack.browser_notice(code)}")
            for leak in ("secret", "user:pw", "other.test", "not-a-url", "example.com"):
                self.assertNotIn(leak, reply)
            self.assertIsNone(self.state.db.execute(
                "SELECT * FROM browser_tasks WHERE task_id=?", (index,)).fetchone())
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM call_attempts").fetchone()[0], 0)
        kwargs = self.web.chat_postMessage.call_args.kwargs
        self.assertEqual((kwargs["parse"], kwargs["mrkdwn"]), ("none", False))

    def test_channel_browsing_request_never_exposes_text_or_runs(self):
        text = self.base_config().replace(
            'user_id = "U1"\n', 'user_id = "U1"\nchannel_ids = ["C1"]\n')
        self.path.write_text(text)
        bridge = slack.Bridge(self.home, self.load_slack(), "B1", bot_user_id="U9")
        req = request("EvC1", type="app_mention", channel="C1", channel_type=None,
                      text="<@U9> 浏览 https://example.com/ 概括")
        bridge.receive(self.socket, req)
        self.assertEqual(self.state.db.execute(
            "SELECT count(*) FROM browser_tasks").fetchone()[0], 0)
        row = self.task(1)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["task"], "[浏览请求未执行：channel_use_dm]")
        self.socket.send_socket_mode_response.assert_called_with({"envelope_id": "envelope"})
        bridge.deliver_one(self.state, self.web)
        self.assertEqual(self.web.chat_postMessage.call_args.kwargs["text"],
                         "Task #1 · cancelled\n" + slack.browser_notice("channel_use_dm"))
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM call_attempts").fetchone()[0], 0)

    def test_without_restricted_mode_browsing_text_is_ordinary_chat(self):
        self.path.write_text(self.base_config(browser=False))
        self.send("浏览 https://example.com/ 概括")
        self.assertEqual(self.task(1)["status"], "queued")
        self.assertEqual(self.state.db.execute(
            "SELECT count(*) FROM browser_tasks").fetchone()[0], 0)
        self.assertIsNone(self.state.browser_binding(1, tomllib.loads(self.path.read_text())))
        self.tick()
        self.assertEqual(self.task(1)["status"], "succeeded")
        self.assertEqual(json.loads(self.codex_capture.read_text())["server"], None)

    def test_redelivery_deduplicates_and_route_failure_rolls_back(self):
        self.send("浏览 https://example.com/ 概括", "Ev1")
        self.send("浏览 https://example.com/ 概括", "Ev1")
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM browser_tasks").fetchone()[0], 1)
        self.assertEqual(len(self.state.status(None)), 1)
        self.state.db.execute("""CREATE TRIGGER fail BEFORE INSERT ON browser_tasks
            BEGIN SELECT raise(ABORT, 'private'); END""")
        with redirect_stderr(io.StringIO()) as errors:
            self.bridge.receive(self.socket, request("Ev9", text="浏览 https://example.com/"))
        self.state.db.execute("DROP TRIGGER fail")
        self.assertNotIn("private", errors.getvalue())
        self.assertEqual(len(self.state.status(None)), 1)
        self.assertEqual(self.socket.send_socket_mode_response.call_count, 2)

    # ---- execution ------------------------------------------------------

    def test_restricted_task_reads_once_and_returns_provenance(self):
        self.send("浏览 https://example.com/ 告诉我核验码和剩余座位")
        self.bridge.deliver_one(self.state, self.web)
        self.assertEqual(self.web.chat_postMessage.call_args.kwargs["text"],
                         "Task #1 · 已入队（queued）\n已入队，等待执行。")
        self.tick(VARDNOX_SLACK_BOT_TOKEN="xoxb-secret", VARDNOX_TEST_KEY="sk-secret")
        row = self.state.status(1)
        self.assertEqual(row["status"], "succeeded")
        self.assertIn("核验码 AB12CD", row["result"])
        record = self.state.db.execute("SELECT * FROM browser_tasks WHERE task_id=1").fetchone()
        self.assertEqual(record["browser_outcome"], "read")
        self.assertEqual(record["final_url"], "https://example.com/")
        self.assertEqual(record["title"], "Example Domain")
        self.assertRegex(record["read_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM call_attempts").fetchone()[0], 1)
        # One navigation for two read_page calls: the second is served from cache.
        self.assertEqual(self.nav_log.read_text().splitlines(), ["https://example.com/"])
        capture = json.loads(self.codex_capture.read_text())
        prompt = capture["prompt"]
        for absent in ("## Identity", "## User", "## Goals", "**Memory**", "Memory (reference only)"):
            self.assertNotIn(absent, prompt)
        self.assertIn("https://example.com/", prompt)
        self.assertEqual((self.tools_file.read_text()), "read_page")
        server = capture["server"]
        self.assertEqual(server["enabled_tools"], ["read_page"])
        self.assertIn("browser_reader.py", " ".join(server["args"]))
        mcp = json.loads(self.mcp_marker.read_text())
        self.assertIsNone(mcp["env"]["VARDNOX_SLACK_BOT_TOKEN"])
        self.assertIsNone(mcp["env"]["VARDNOX_TEST_KEY"])
        self.assertIn("--no-webmcp", mcp["argv"])
        self.assertIn("--block-service-workers", mcp["argv"])
        self.assertEqual(mcp["argv"][mcp["argv"].index("--allowed-origins") + 1], "https://example.com")
        self.assertNotIn("xoxb-secret", "\n".join(mcp["argv"]))
        self.bridge.deliver_one(self.state, self.web)
        text = self.web.chat_postMessage.call_args.kwargs["text"]
        self.assertTrue(text.startswith("Task #1 · succeeded\n来源 https://example.com/"))
        self.assertIn("Example Domain", text)
        self.assertIn("读取于", text)
        self.assertIn("核验码 AB12CD", text)
        self.assertLessEqual(len(text), 4000)

    def test_model_answering_without_calling_tool_fails_without_success(self):
        self.write_codex(mode="no_tool")
        self.send("浏览 https://example.com/ 概括")
        with redirect_stderr(io.StringIO()), self.assertRaises(Exception):
            self.call("work", "--execute", "--once")
        row = self.task(1)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error_code"], "browser_no_read")
        self.assertIsNone(row["result"])
        self.assertEqual(self.state.db.execute(
            "SELECT browser_outcome FROM browser_tasks WHERE task_id=1").fetchone()[0], None)
        self.assertEqual(self.state.db.execute("SELECT used FROM policy_days").fetchone()[0], 1)
        self.bridge.deliver_one(self.state, self.web)
        self.bridge.deliver_one(self.state, self.web)
        self.assertEqual(self.web.chat_postMessage.call_args.kwargs["text"], "Task #1 · failed")

    def test_oversized_reply_keeps_trusted_provenance_first(self):
        self.write_codex()
        # Model output is long and full of mentions and link-like text.
        text = self.codex.read_text().replace(
            'reply = ("读不到。" + text) if out.get("isError") else ("网页内容：" + text)',
            'reply = ("读不到。" + text) if out.get("isError") else ("网页内容：" + text + '
            '" <@U2> <!here> https://evil.test/?x=1 " + "长" * 6000)')
        self.codex.write_text(text, encoding="utf-8")
        self.codex.chmod(0o700)
        self.send("浏览 https://example.com/")
        self.tick()
        self.assertEqual(self.task(1)["status"], "succeeded")
        self.bridge.deliver_one(self.state, self.web)
        self.bridge.deliver_one(self.state, self.web)
        kwargs = self.web.chat_postMessage.call_args.kwargs
        body = kwargs["text"]
        self.assertEqual(len(body), 4000)
        self.assertTrue(body.startswith("Task #1 · succeeded\n来源 https://example.com/"))
        self.assertIn("读取于", body)
        self.assertIn("vardnox status 1", body)
        self.assertEqual((kwargs["mrkdwn"], kwargs["parse"], kwargs["unfurl_links"],
                          kwargs["unfurl_media"]), (False, "none", False, False))

    def test_page_failure_is_cancelled_keeps_charge_and_does_not_touch_failure_counter(self):
        self.write_mcp(nav_ok=False)
        self.state.db.execute("UPDATE policy_state SET failure_count=1 WHERE id=1")
        self.send("浏览 https://example.com/ 概括")
        self.tick()
        row = self.task(1)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["error_code"], "page_unreachable")
        self.assertIsNone(row["result"])
        self.assertEqual(self.state.db.execute("SELECT used FROM policy_days").fetchone()[0], 1)
        self.assertEqual(self.state.db.execute(
            "SELECT failure_count FROM policy_state").fetchone()[0], 1)
        self.assertEqual(tuple(self.state.db.execute(
            "SELECT browser_outcome, browser_reason FROM browser_tasks WHERE task_id=1").fetchone()),
            ("unavailable", "page_unreachable"))
        self.bridge.deliver_one(self.state, self.web)
        self.bridge.deliver_one(self.state, self.web)
        self.assertEqual(self.web.chat_postMessage.call_args.kwargs["text"],
                         "Task #1 · cancelled\n" + slack.browser_notice("page_unreachable"))

    def test_preflight_failure_cancels_only_the_browsing_task_and_chat_still_runs(self):
        self.send("浏览 https://example.com/ 概括")
        # Break the browser runtime after the queue was filled.
        self.mcp.write_text(self.mcp.read_text().replace("--no-webmcp ", ""), encoding="utf-8")
        self.mcp.chmod(0o700)
        with redirect_stderr(io.StringIO()):
            self.call("work", "--execute", "--once")
        row = self.task(1)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["error_code"], "browser_unavailable")
        self.assertFalse(self.codex_capture.exists())
        self.send("普通聊天", "Ev2")
        self.tick()
        self.assertEqual(self.task(2)["status"], "succeeded")
        self.assertIsNone(json.loads(self.codex_capture.read_text())["server"])
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM call_attempts").fetchone()[0], 1)

    def test_revoked_origin_cancels_queued_task_without_charge(self):
        self.send("浏览 https://example.com/ 概括")
        self.path.write_text(self.base_config(origins='["https://other.test"]'))
        with redirect_stderr(io.StringIO()):
            self.tick()
        row = self.task(1)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["error_code"], "browser_denied")
        self.assertFalse(self.codex_capture.exists())
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM call_attempts").fetchone()[0], 0)

    def test_ordinary_tasks_never_inherit_browser_tools(self):
        self.send("浏览 https://example.com/ 概括")
        self.send("今天天气怎么样", "Ev2")
        self.tick()
        self.assertEqual(self.task(1)["status"], "succeeded")
        self.assertEqual(self.task(2)["status"], "queued")
        self.tick()
        self.assertEqual(self.task(2)["status"], "succeeded")
        self.assertIsNone(json.loads(self.codex_capture.read_text())["server"])
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM call_attempts").fetchone()[0], 2)

    def test_cli_and_scheduled_tasks_do_not_inherit_browsing(self):
        # Text alone never grants browsing: only a Slack DM binding does.
        self.call("enqueue", "浏览 https://example.com/ 概括")
        self.tick()
        self.assertEqual(self.task(1)["status"], "succeeded")
        self.assertIsNone(json.loads(self.codex_capture.read_text())["server"])
        self.state.add_schedule("浏览 https://example.com/ 定时", "every", "60", 0)
        self.tick()
        self.assertEqual(self.task(2)["status"], "succeeded")
        self.assertIsNone(json.loads(self.codex_capture.read_text())["server"])
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM browser_tasks").fetchone()[0], 0)
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM call_attempts").fetchone()[0], 2)

    def test_binding_change_between_claim_and_reservation_cancels_without_charge(self):
        from vardnox.core import supervisor
        self.send("浏览 https://example.com/ 概括")
        job = self.state.claim(time.time() + 1)
        self.assertEqual(job["id"], 1)
        config = tomllib.loads(self.path.read_text())
        # Persisted binding changes after the worker computed the binding.
        self.state.db.execute("UPDATE slack_messages SET channel='C1' WHERE task_id=1")
        harness = Mock()
        harness.run.return_value = "should never run"
        done = supervisor.execute(
            self.home, self.state, harness, job, 20, lock_fd=0, config=config,
            browser_binding=("https://example.com/", "https://example.com"))
        self.assertTrue(done)
        harness.run.assert_not_called()
        row = self.task(1)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["error_code"], "browser_denied")
        self.assertEqual(tuple(self.state.db.execute(
            "SELECT browser_outcome, browser_reason FROM browser_tasks WHERE task_id=1").fetchone()),
            ("denied", "authorization_changed"))
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM call_attempts").fetchone()[0], 0)


class SlackBrowserMigrationAndPolicyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        initialize(self.home)
        self.path = self.home / "config.toml"

    def test_dangerous_slack_plus_full_browser_combination_is_rejected(self):
        self.path.write_text(
            "execution_enabled = true\n" + SLACK +
            f'\n[harness]\nname = "codex"\nexecutable = {json.dumps(sys.executable)}\n' +
            f'\n[browser]\nenabled = true\ncommand = {json.dumps(sys.executable)}\n')
        with self.assertRaisesRegex(ValueError, "slack_dm"):
            from vardnox.core.browser import load_browser_config
            load_browser_config(tomllib.loads(self.path.read_text()))
        with self.assertRaisesRegex(ValueError, "slack_dm"):
            with redirect_stdout(io.StringIO()):
                cli(load_harness, ["--home", str(self.home), "check"])

    def legacy_state(self):
        state = State(self.home)
        self.addCleanup(state.db.close)
        state.db.execute("""CREATE TABLE slack_messages (
            task_id INTEGER PRIMARY KEY, event_id TEXT UNIQUE NOT NULL, app_id TEXT NOT NULL,
            team_id TEXT NOT NULL, user_id TEXT NOT NULL, bot_id TEXT NOT NULL,
            channel TEXT NOT NULL, thread_ts TEXT NOT NULL, delivery TEXT NOT NULL DEFAULT 'pending')""")
        state.enqueue("浏览 https://example.com/ 旧任务", 0)
        state.db.execute("""INSERT INTO slack_messages(task_id,event_id,app_id,team_id,user_id,bot_id,
            channel,thread_ts) VALUES (1,'EvOld','A1','T1','U1','B1','D1','1.1')""")
        self.path.write_text(
            "execution_enabled = true\ntimeout_seconds = 5\n" + SLACK + """
[browser]
enabled = true
mode = "slack_dm"
allowed_origins = ["https://example.com"]
command = "%s"
""" % sys.executable)
        return state

    def _interrupt_upgrade(self, state):
        changes = 0

        def interrupt_second_column(action, *args):
            nonlocal changes
            if action == sqlite3.SQLITE_ALTER_TABLE:
                changes += 1
                if changes == 2:
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        state.db.set_authorizer(interrupt_second_column)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                slack._prepare(state)
        finally:
            state.db.set_authorizer(None)
        self.assertEqual(changes, 2)

    def _assert_read_only_status(self, state):
        state.db.execute("UPDATE slack_messages SET delivery='sending'")
        before = list(state.db.iterdump())
        with redirect_stdout(io.StringIO()) as output:
            slack.run(self.home, "status", "", "")
        rows = json.loads(output.getvalue())
        self.assertEqual(rows, [dict(task_id=1, status="queued", delivery="sending",
                                     browser_outcome=None, browser_reason=None)])
        self.assertEqual(list(state.db.iterdump()), before)

    def test_r09_status_reads_old_routes_without_mutation(self):
        self._assert_read_only_status(self.legacy_state())

    def test_r09_status_reads_partial_routes_without_mutation(self):
        state = self.legacy_state()
        self._interrupt_upgrade(state)
        self._assert_read_only_status(state)

    def test_r09_interrupted_upgrade_is_retryable_and_preserves_history(self):
        state = self.legacy_state()
        db = state.db
        with state.write_transaction():
            now = time.time()
            job = state.claim(now)
            self.assertTrue(state.policy.reserve(job["id"], now))
            state.finish(job["id"], "succeeded", result="historical answer")
        db.execute("UPDATE slack_messages SET delivery='sent'")
        before = list(map(tuple, db.execute("SELECT * FROM tasks")))
        self._interrupt_upgrade(state)
        slack._prepare(state)
        slack._prepare(state)
        self.assertEqual(list(map(tuple, db.execute("SELECT * FROM tasks"))), before)
        self.assertEqual(tuple(db.execute(
            "SELECT event_id,delivery,browser_url,browser_outcome,browser_reason "
            "FROM slack_messages").fetchone()), ("EvOld", "sent", None, None, None))
        self.assertFalse(state.is_browser_task(1))
        self.assertEqual(tuple(db.execute("SELECT task_id,charged_at FROM call_attempts").fetchone()),
                         (job["id"], now))
        self.assertEqual(db.execute("SELECT sum(used) FROM policy_days").fetchone()[0], 1)
        self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_legacy_slack_table_gains_nullable_columns_and_old_rows_get_no_authority(self):
        state = self.legacy_state()
        slack._prepare(state)
        slack._prepare(state)  # Idempotent second upgrade.
        columns = {row["name"] for row in state.db.execute("PRAGMA table_info(slack_messages)")}
        for name in ("browser_url", "browser_outcome", "browser_reason"):
            self.assertIn(name, columns)
        self.assertIsNone(state.db.execute(
            "SELECT browser_url FROM slack_messages WHERE task_id=1").fetchone()[0])
        # History is kept and never promoted to an authorised browsing task.
        self.assertEqual(state.db.execute("SELECT task FROM tasks WHERE id=1").fetchone()[0],
                         "浏览 https://example.com/ 旧任务")
        self.assertFalse(state.is_browser_task(1))
        self.assertIsNone(state.browser_binding(1, tomllib.loads(self.path.read_text())))
        self.assertEqual(state.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_policy_pause_keeps_browsing_task_queued_without_preflight(self):
        from unittest.mock import patch
        state = State(self.home)
        self.addCleanup(state.db.close)
        slack._prepare(state)
        self.path.write_text(
            "execution_enabled = true\ntimeout_seconds = 5\ntimeout_seconds = 5\n" + SLACK)
        # Queue a browsing task with restricted config, then pause the instance.
        self.path.write_text(
            "execution_enabled = true\ntimeout_seconds = 5\n" + SLACK + """
[browser]
enabled = true
mode = "slack_dm"
allowed_origins = ["https://example.com"]
command = "%s"
""" % sys.executable)
        conf = slack.load_slack_config(tomllib.loads(self.path.read_text()))
        bridge = slack.Bridge(self.home, conf, "B1")
        bridge.receive(Mock(), request("Ev1", text="浏览 https://example.com/ 概括"))
        self.assertEqual(state.db.execute("SELECT status FROM tasks WHERE id=1").fetchone()[0],
                         "queued")
        with state.write_transaction():
            state.db.execute("UPDATE policy_state SET failure_count=3 WHERE id=1")
        harness = Mock()
        harness.check.return_value = "offline"
        harness.check_browser.return_value = "browser"
        with redirect_stdout(io.StringIO()), patch("vardnox.core.scheduler.time.sleep"):
            from vardnox.core.scheduler import work
            work(self.home, state, lambda config: harness, once=True)
        harness.check_browser.assert_not_called()
        harness.run.assert_not_called()
        self.assertEqual(state.db.execute("SELECT status FROM tasks WHERE id=1").fetchone()[0],
                         "queued")

    def test_instance_without_slack_tables_has_no_browser_authority(self):
        plain_home = self.root / "plain"
        initialize(plain_home)
        state = State(plain_home)
        self.addCleanup(state.db.close)
        self.path.write_text(
            "execution_enabled = true\ntimeout_seconds = 5\n" + SLACK + """
[browser]
enabled = true
mode = "slack_dm"
allowed_origins = ["https://example.com"]
command = "%s"
""" % sys.executable)
        config = tomllib.loads(self.path.read_text())
        task_id = state.enqueue("浏览 https://example.com/", 0)
        self.assertFalse(state.is_browser_task(task_id))
        self.assertIsNone(state.browser_binding(task_id, config))
        state.db.execute("UPDATE tasks SET status='running' WHERE id=?", (task_id,))
        state.finish(task_id, "succeeded", result="plain")
        self.assertEqual(state.db.execute(
            "SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()[0], "succeeded")


if __name__ == "__main__":
    unittest.main()
