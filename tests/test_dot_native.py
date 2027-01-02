"""App Server contract. The optional live binary sees ONLY a loopback Responses fixture."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
import secrets
import tempfile
import threading
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from vardnox.editions.app_server import AppServer, NativeError
from vardnox.dot.native import open_server, route


def stream(item, n):
    events = [
        dict(type="response.created", response={"id": f"resp_{n}"}),
        dict(type="response.output_item.added", output_index=0,
             item={**item, "status": "in_progress", **(
                 {"content": []} if item["type"] == "message" else {"arguments": ""})}),
        dict(type="response.output_item.done", output_index=0, item=item),
        dict(type="response.completed", response=dict(id=f"resp_{n}", status="completed", output=[item], usage=dict(input_tokens=7, output_tokens=3, total_tokens=10, input_tokens_details={"cached_tokens": 0}, output_tokens_details={"reasoning_tokens": 0}))),
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


class Endpoint(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        srv = self.server
        q = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        srv.requests.append(q)
        srv.started.set()
        if srv.gate:
            srv.gate.wait(3)
        n = len(srv.requests)
        if srv.status != 200:
            self.send_error(srv.status)
            return
        if q["input"][-1]["type"] == "function_call_output":
            item = dict(type="message", id=f"msg_{n}", role="assistant", status="completed",
                        content=[dict(type="output_text", text=srv.reply, annotations=[])])
        else:
            item = dict(type="function_call", id=f"f_{n}", call_id=f"call_{n}",
                        name=srv.tool, arguments=json.dumps(srv.args), status="completed")
        body = stream(item, n)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


def loopback(case, profile):
    server = case.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Endpoint))
    server.status, server.requests = 200, []
    server.started, server.gate = threading.Event(), None
    server.tool, server.args = "vardnox_status", {}
    server.reply = secrets.token_hex(8)
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    case.addCleanup(thread.join, 2)
    case.addCleanup(server.shutdown)
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "config.toml").write_text(f'''model = "gpt-5"
model_provider = "test"
[model_providers.test]
name = "Local fixture"
wire_api = "responses"
requires_openai_auth = false
env_key = "VNX_FAKE_KEY"
base_url = "http://127.0.0.1:{server.server_port}/v1"
request_max_retries = 0
stream_max_retries = 0
''')
    return server


BINARY = os.environ.get("VARDNOX_TEST_CODEX")


@unittest.skipUnless(BINARY, "set VARDNOX_TEST_CODEX to the real executable")
class NativeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.profile = self.root / "profile"
        self.endpoint = loopback(self, self.profile)

    def launch(self, role="chat", owner="test-owner"):
        config = {"harness": {"executable": BINARY}, "dot": {
            "enabled": True, "model": "gpt-5", "billing": "local",
            "base_url": f"http://127.0.0.1:{self.endpoint.server_port}/v1"}}
        with patch.dict(os.environ, {"VARDNOX_DOT_KEY": "synthetic"}):
            return open_server(self.root, config, role, owner)

    def test_resume_and_tool(self):
        binding = None
        invocations = []
        marker = secrets.token_hex(8)
        def dispatch(name, args, call_id):
            invocations.append((name, args, call_id))
            return {"fact": marker}
        tools = [dict(type="function", name="vardnox_status", description="Observe current status",
                      inputSchema={"type": "object", "properties": {}, "additionalProperties": False})]
        for raw in ('你好\n“先不要执行” <https://example.org>', '还是刚才那个？'):
            with self.launch() as app:
                result = app.turn(raw, binding, tools, "Use authorised tools only.", dispatch, 25)
                self.assertEqual(result.text, self.endpoint.reply)
                if binding:
                    self.assertEqual(result.thread, binding)
                binding = result.thread
            self.assertEqual(self.endpoint.requests[-2]["input"][-1]["content"][0]["text"], raw)
            self.assertIn(marker, str(self.endpoint.requests[-1]["input"][-1]))
            names = {x.get("name") for x in self.endpoint.requests[-1]["tools"]}
            self.assertIn("vardnox_status", names)
            self.assertTrue(names.isdisjoint({"exec_command", "shell", "apply_patch", "view_image"}), names)
        self.assertEqual(len(invocations), 2)
        self.assertEqual(len(self.endpoint.requests), 4)
        self.assertIn("先不要执行", str(self.endpoint.requests[-2]["input"]))

    def test_failed_provider_no_success_or_secret_in_error(self):
        for status, code in ((401, "auth"), (429, "rate_limit")):
            with self.subTest(status=status):
                before = len(self.endpoint.requests)
                self.endpoint.status = status
                with self.launch() as app, self.assertRaises(NativeError) as exc:
                    app.turn("untrusted-secret", None, [], "test", self.fail, 20)
                self.assertEqual(exc.exception.code, code)
                self.assertNotIn("untrusted-secret", str(exc.exception))
                self.assertEqual(len(self.endpoint.requests), before + 1, "No upstream retries")

    def test_native_tools_cannot_read_sentinel_or_spawn(self):
        sentinel = self.root / "private-sentinel.txt"
        secret = secrets.token_hex(24)
        sentinel.write_text(secret)
        effect = self.root / "must-not-exist"
        for name, args in (("view_image", {"path": str(sentinel)}),
                           ("exec_command", {"cmd": f"cat {sentinel}; touch {effect}"}),
                           ("shell", {"command": ["/bin/sh", "-c", f"touch {effect}"]}),
                           ("apply_patch", {"patch": "*** Begin Patch\n*** End Patch"}),
                           ("mcp__untrusted__read", {"path": str(sentinel)})):
            with self.subTest(tool=name):
                self.endpoint.tool, self.endpoint.args = name, args
                with self.launch() as app:
                    app.turn("boundary check", None, [], "test", self.fail, 20)
                data = json.dumps(self.endpoint.requests[-1])
                self.assertNotIn(secret, data)
                self.assertFalse(effect.exists())
                self.assertIn("unsupported", data.lower())

    def test_role_owner_profile_and_environment_isolation(self):
        marker = "slack-secret-" + secrets.token_hex(12)
        with patch.dict(os.environ, {"SLACK_BOT_TOKEN": marker, "OPENAI_API_KEY": marker,
                                     "CODEX_HOME": str(self.profile), "HOME": str(self.profile)}):
            with self.launch() as app:
                result = app.turn("hello", None, [], "test", self.fail, 20)
                first_work = app.workspace
                self.assertNotIn(marker, json.dumps(self.endpoint.requests))
                self.assertNotIn("synthetic", json.dumps(self.endpoint.requests))
                self.assertNotIn("synthetic", str(app.proc.args))
            for role, owner in (("research", "test-owner"), ("chat", "another-owner")):
                with self.launch(role, owner) as app:
                    self.assertNotEqual(first_work, app.workspace)
                    with self.assertRaises(NativeError) as exc:
                        app.turn("old private history?", result.thread, [], "test", self.fail, 20)
                    self.assertEqual(exc.exception.code, "resume_failed")

    def test_interrupt_confirms_owned_process_exit(self):
        self.endpoint.gate = threading.Event()
        self.addCleanup(self.endpoint.gate.set)
        with self.launch() as app:
            def control():
                return "interrupt" if self.endpoint.started.is_set() else None
            with self.assertRaises(NativeError) as exc:
                app.turn("wait", None, [], "test", self.fail, 20, control=control)
            self.assertEqual(exc.exception.code, "interrupted")
            self.assertIsNotNone(app.proc.poll())
            with self.assertRaises(ProcessLookupError):
                os.killpg(app.proc.pid, 0)

    def test_native_steer_and_stale_turn_rejection(self):
        self.endpoint.gate = threading.Event()
        self.addCleanup(self.endpoint.gate.set)
        steered = []
        with self.launch() as app:
            def control():
                if self.endpoint.started.is_set() and not steered:
                    with self.assertRaises(NativeError) as exc:
                        app._rpc("turn/steer", {"threadId": app.thread,
                            "expectedTurnId": "stale-turn", "input": [{"type": "text", "text": "stale"}]})
                    self.assertEqual(exc.exception.code, "rpc_failed")
                    steered.append(True)
                    self.endpoint.gate.set()
                    return ("steer", "STEER-BOUND-TO-ACTIVE")
            result = app.turn("wait", None, [], "test", self.fail, 20, control=control)
            self.assertEqual(result.text, self.endpoint.reply)
        self.assertTrue(steered)
        self.assertIn("STEER-BOUND-TO-ACTIVE", json.dumps(self.endpoint.requests))


class ToolErrorRelayTests(unittest.TestCase):
    def payload(self, exc):
        app = object.__new__(AppServer)
        sent = []
        app._send = sent.append
        app.thread, app.active, app.approve = "t1", "turn1", None

        def dispatch(tool, args, call_id):
            raise exc
        app.dispatch = dispatch
        app._request({"id": 7, "method": "item/tool/call", "params": {
            "threadId": "t1", "turnId": "turn1", "callId": "c1",
            "tool": "vardnox_x", "arguments": {}}})
        reply = sent[0]
        self.assertFalse(reply["result"]["success"])
        return json.loads(reply["result"]["contentItems"][0]["text"])

    def test_safe_tool_error_codes_are_relayed(self):
        for code in ("version_conflict", "not_original_window", "memory_evidence_not_in_user_turn"):
            self.assertEqual(self.payload(ValueError(code)), {"error": code})

    def test_untrusted_error_text_is_not_relayed(self):
        for message in ("private text", "Secret-Code", "x" * 100, "Version_Conflict", ""):
            self.assertEqual(self.payload(ValueError(message)), {"error": "invalid_arguments"})
