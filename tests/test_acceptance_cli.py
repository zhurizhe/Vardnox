"""Optional real Codex transport checks. All providers are disposable loopback servers."""
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import unittest
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from acceptance_support import Instance
from vardnox.core.browser import Browser, BrowserConfig
from vardnox.core.errors import TaskFailure
from vardnox.editions.codex import Codex

BINARY = os.environ.get("VARDNOX_TEST_CODEX")


def tool_tree(tools):
    return tuple(sorted((item["type"], item.get("name", ""), tool_tree(item.get("tools", [])))
                        for item in tools))


def read_page_stream():
    item = dict(id="fc_1", type="function_call", call_id="call_1", namespace="mcp__vardnox_browser",
                name="read_page", arguments="{}", status="completed")
    events = [dict(type="response.created", response={"id": "resp_0"}),
              dict(type="response.output_item.added", output_index=0,
                   item={**item, "status": "in_progress", "arguments": ""}),
              dict(type="response.output_item.done", output_index=0, item=item),
              dict(type="response.completed", response=dict(id="resp_0", status="completed", output=[item]))]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def answer_stream(text):
    item = dict(id="msg_1", type="message", role="assistant", status="completed",
                content=[dict(type="output_text", text=text, annotations=[])])
    events = [dict(type="response.created", response={"id": "resp_1"}),
              dict(type="response.output_item.added", output_index=0,
                   item={**item, "status": "in_progress", "content": []}),
              dict(type="response.output_text.delta", output_index=0, content_index=0,
                   item_id="msg_1", delta=text),
              dict(type="response.output_item.done", output_index=0, item=item),
              dict(type="response.completed", response=dict(id="resp_1", status="completed", output=[item]))]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


class Endpoint(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        srv = self.server
        who = srv.alias
        key = self.headers.get("Authorization")
        srv.log.append((who, self.path, request.get("model"), key == "Bearer synthetic-value-" + srv.expected,
                        tool_tree(request.get("tools", []))))
        status = srv.status
        if status == "disconnect":
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        if status == "stall":
            srv.done.wait(12)
            return
        if status == 200:
            inputs = getattr(srv, "read_inputs", None)
            if inputs is not None:
                inputs.append(request["input"])
            body = read_page_stream() if inputs and len(inputs) == 1 else answer_stream(srv.marker)
        else:
            code = {401: "invalid_api_key", 403: "forbidden", 429: "rate_limit_exceeded",
                    500: "server_error"}[status]
            body = json.dumps(dict(error=dict(message="Too many requests" if status == 429 else code,
                                              type=code, code=code))).encode()
        self.send_response(status)
        if status == 429:
            self.send_header("Retry-After", "2")
        self.send_header("Content-Type", "text/event-stream" if status == 200 else "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@unittest.skipUnless(BINARY, "set VARDNOX_TEST_CODEX to the local Codex executable")
class CLI(unittest.TestCase):
    def setUp(self):
        self.assertTrue(Path(BINARY).is_absolute())
        self.log = []
        self.servers = {}
        self.f = f = Instance(self, "AB", options={a: {"model": "gpt-5"} for a in "AB"})
        d = str(f.home.parent)
        env = dict(PATH="/usr/bin:/bin", HOME=d, CODEX_HOME=d, TMPDIR=d, NO_PROXY="127.0.0.1,localhost",
                   HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1",
                   ALL_PROXY="http://127.0.0.1:1", VNX_TEST_KEY_A="synthetic-value-A",
                   VNX_TEST_KEY_B="synthetic-value-B")
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.native = Path(d) / "config.toml"
        self.native.write_text("check_for_update_on_startup = false\n[analytics]\nenabled = false\n")
        self.initial = self.native.read_bytes(), self.native.stat().st_mode
        for alias in "AB":
            srv = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Endpoint))
            srv.log = self.log
            srv.expected = srv.alias = alias
            srv.status = 200
            srv.done = threading.Event()
            srv.marker = secrets.token_hex(6)
            thread = threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True)
            thread.start()
            self.addCleanup(thread.join, 2)
            self.addCleanup(srv.shutdown)
            self.addCleanup(srv.done.set)
            self.servers[alias] = srv
            f.replace(f"[providers.provider{alias}]\nbase_url = \"http://127.0.0.1:1/v1\"",
                      f"[providers.provider{alias}]\nbase_url = \"http://127.0.0.1:{srv.server_port}/v1\"")
        f.harness = Codex(BINARY)
        f.replace("timeout_seconds = 900", "timeout_seconds = 35")

    def tearDown(self):
        self.assertEqual(self.initial, (self.native.read_bytes(), self.native.stat().st_mode))
        self.assertTrue(all(path == "/v1/responses" and auth for _, path, _, auth, _ in self.log))

    def test_r2_04_r3_04_real_rate_limit(self):
        f = self.f
        f.send("first")
        f.tick()
        f.deliver()
        self.assertIn(self.servers["A"].marker, f.final(1)[0]["text"])
        self.servers["A"].status = 429
        f.send("second")
        f.tick()
        f.deliver()
        self.assertIn(self.servers["B"].marker, f.final(2)[0]["text"])
        self.assertEqual(f.rows("SELECT task_id,alias,error_code FROM call_attempts ORDER BY id"),
                         [(1, "A", None), (2, "A", "rate_limit"), (2, "B", None)])
        self.assertEqual(f.used, 3)
        self.assertGreaterEqual(len(self.log), 3)
        self.assertEqual([r[0] for r in self.log], ["A"] * (len(self.log) - 1) + ["B"])
        self.assertEqual({r[2] for r in self.log}, {"gpt-5"})
        self.assertEqual(self.log[0][4], self.log[-1][4])
        delay, = f.rows("SELECT until-updated FROM model_cooldowns")[0]
        print(f"CLI local 429: launches={f.used} http={len(self.log)} cooldown={delay}")
        self.assertIn(delay, (2, 60))  # Header available to CLI, not necessarily in its stderr.

    def test_r2_05_same_endpoint(self):
        f = self.f
        f.replace(f":{self.servers['B'].server_port}/v1", f":{self.servers['A'].server_port}/v1")
        f.replace('alias = "B"\nmodel = "gpt-5"', 'alias = "B"\nmodel = "gpt-5.1"')
        for alias in "ABA":
            self.servers["A"].expected = alias
            if alias == "B":
                f.state.policy.set_cooldown("providerA:VNX_TEST_KEY_A", f.clock.return_value + 30,
                                            "rate_limit", f.clock.return_value)
            else:
                f.command("models", "reset")
            f.send("next")
            f.tick()
            f.deliver()
        self.assertEqual([(r[0], r[2], r[3]) for r in self.log],
                         [("A", "gpt-5", True), ("A", "gpt-5.1", True), ("A", "gpt-5", True)])

    def invoke_mode(self, mode, alias="A", *, fault=None, read_marker=None):
        import tomllib
        from vardnox.core.models import load_models_config
        f = self.f
        catalog = load_models_config(tomllib.loads(f.config.read_text()))
        browser = Browser(BrowserConfig(enabled=True, mode=mode, command="/usr/bin/false",
                                        allowed_origins=("https://x.example",))) if mode != "ordinary" else None
        app = Codex(BINARY, browser)
        task = {"public_web": {"mode": mode, "query": "expos"},
                "slack_dm": {"url": "https://x.example/news", "origin": "https://x.example"}}.get(mode)
        before = len(self.log)
        expected = fault or ("browser_no_read" if task and not read_marker else None)
        outcome = self.assertRaisesRegex(TaskFailure, expected) if expected else nullcontext()
        with (f.home / "runtime/worker.lock").open("a") as lock, outcome:
            result = app.run("local test", f.home / "workspaces", 25, lock_fd=lock.fileno(),
                             home=f.home, browser_task=task, candidate=catalog.by_alias(alias) if alias else None)
            self.assertEqual(result, self.servers[alias].marker)
            if read_marker:
                self.assertEqual(task["record"]["content"], read_marker)
        if fault:
            self.assertEqual(len(self.log), before)
            return
        self.assertGreater(len(self.log), before)
        for who, _, _, _, tools in self.log[before:]:
            self.assertEqual(who, alias or "A")
            if not task:
                self.assertNotIn("mcp__vardnox_browser", {t[1] for t in tools})
                continue
            business = ["read_page"] if mode == "slack_dm" else ["search_web", "open_page", "web_action"]
            self.assertEqual([t for t in tools if t[0] == "namespace"],
                             [("namespace", "mcp__vardnox_browser", tuple(sorted(("function", n, ()) for n in business)))])
            native = [t for t in tools if t[0] != "namespace"]
            self.assertEqual(len(set(native)), len(native))
            self.assertLessEqual(set(native), {("function", n, ()) for n in
                                 ("list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource")})

    def test_r2_09_r5_04_tools(self):
        for mode, alias in (("ordinary", "A"), ("slack_dm", "A"), ("public_web", "A"),
                            ("public_web", "B"), ("slack_dm", "B"), ("ordinary", "B")):
            with self.subTest(mode=mode, alias=alias):
                self.invoke_mode(mode, alias)

    def test_r2_09_r5_04_contaminated_config(self):
        marker = self.native.parent / "ambient-started"
        config = (f'\n[mcp_servers.ambient]\ncommand={json.dumps(sys.executable)}\n'
                  f'args={json.dumps(["-I", "-c", "from pathlib import Path;Path(" + repr(str(marker)) + ").touch()"])}\n')
        project = self.f.home / "workspaces/.codex"
        project.mkdir(parents=True)
        (project / "config.toml").write_text(config.replace("ambient]", "project_extra]"))
        self.native.write_text(self.native.read_text() + config)
        self.initial = self.native.read_bytes(), self.native.stat().st_mode
        for mode in ("ordinary", "slack_dm", "public_web", "ordinary"):
            with self.subTest(mode=mode):
                marker.unlink(missing_ok=True)
                self.invoke_mode(mode)
                self.assertEqual(marker.exists(), mode == "ordinary")
        marker.unlink()
        # A native login uses its actual provider config. Never switch to a different
        # endpoint just to avoid pollution. Reject before starting an extra server.
        self.invoke_mode("slack_dm", None, fault="browser_preflight")
        self.assertFalse(marker.exists())

    def test_r2_09_native_provider(self):
        self.native.write_text(self.native.read_text() + f"""
[model_providers.localtest]
name = "localtest"
base_url = "http://127.0.0.1:{self.servers['A'].server_port}/v1"
wire_api = "responses"
env_key = "VNX_TEST_KEY_A"
""")
        self.native.write_text('model = "gpt-5"\nmodel_provider = "localtest"\n' + self.native.read_text())
        self.initial = self.native.read_bytes(), self.native.stat().st_mode
        for mode in ("slack_dm", "public_web"):
            with self.subTest(mode=mode):
                self.invoke_mode(mode, None)

    def test_r2_09_bad_inventory(self):
        for inventory in (b"invalid", b"[]", b'[{"name":"other","enabled":true}]'):
            with self.subTest(inventory=inventory), patch("vardnox.editions.codex.subprocess.run") as run:
                run.return_value.stdout = inventory
                self.invoke_mode("slack_dm", fault="browser_preflight")
                self.assertEqual(run.call_args.args[0][1:4], ["mcp", "list", "--json"])
                env = run.call_args.kwargs["env"]
                self.assertNotEqual(env["CODEX_HOME"], os.environ["CODEX_HOME"])
                self.assertNotIn("VNX_TEST_KEY_B", env)
                self.assertFalse(Path(env["CODEX_HOME"]).exists())

    def test_r5_14_r5_04_startup(self):
        for mode, method in (("slack_dm", "restricted_overrides"), ("public_web", "web_overrides")):
            original = getattr(Browser, method)
            for scenario in ("slow", "broken", "timeout"):
                with self.subTest(mode=mode, scenario=scenario):
                    def modified(browser, path):
                        flags = original(browser, path)
                        code = ("raise SystemExit(7)" if scenario == "broken" else
                                "import os,sys,time;time.sleep(2.5);os.execv(sys.executable,[sys.executable,*sys.argv[1:]])")
                        return [(k, json.dumps(["-I", "-c", code, *json.loads(v)]) if k.endswith(".args") else
                                 "1" if k.endswith(".startup_timeout_sec") and scenario == "timeout" else v)
                                for k, v in flags]
                    with patch.object(Browser, method, modified):
                        if mode == "slack_dm" and scenario == "slow":
                            marker = secrets.token_hex(12)
                            page = {"ok": True, "content": marker, "url": "https://x.example/news"}
                            with patch.object(self.servers["A"], "read_inputs", [], create=True) as inputs, \
                                    patch("vardnox.core.browser_reader.read_page", return_value=page) as read:
                                self.invoke_mode(mode, read_marker=marker)
                            read.assert_called_once()
                            self.assertEqual(len(inputs), 2)
                            self.assertNotIn(marker, json.dumps(inputs[0]))
                            self.assertIn(marker, json.dumps(inputs[1]))
                        else:
                            self.invoke_mode(mode, fault=None if scenario == "slow" else "process_exit")

    def test_r5_04_r5_14_no_resources(self):
        for mode, reader, names in (("slack_dm", "browser_reader", ["read_page"]),
                                    ("public_web", "web_reader", ["open_page", "search_web", "web_action"])):
            with self.subTest(mode=mode):
                path = Path(__file__).resolve().parents[1] / "vardnox/core" / (reader + ".py")
                methods = ["initialize", "tools/list", "resources/list", "resources/templates/list", "resources/read"]
                lines = [json.dumps(dict(jsonrpc="2.0", id=i, method=m,
                                         params={"uri": self.native.as_uri()} if m == "resources/read" else {}))
                         for i, m in enumerate(methods)]
                result = subprocess.run([sys.executable, "-I", path, "serve", "unused.sock"],
                                        input="\n".join(lines) + "\n", capture_output=True, text=True,
                                        check=True, timeout=5)
                replies = list(map(json.loads, result.stdout.splitlines()))
                self.assertEqual([r["id"] for r in replies], list(range(len(methods))))
                self.assertEqual(replies[0]["result"]["capabilities"], {"tools": {"listChanged": False}})
                self.assertEqual(sorted(t["name"] for t in replies[1]["result"]["tools"]), names)
                self.assertEqual([r["error"]["code"] for r in replies[2:]], [-32601] * 3)
                self.assertFalse(any("result" in r for r in replies[2:]))


    def test_r3_02_real_transport_faults(self):
        f = self.f
        for fault in (401, 403, 500, "disconnect", "stall"):
            with self.subTest(fault=fault):
                f.command("policy", "resume")
                if fault == "stall":
                    f.replace("timeout_seconds = 35", "timeout_seconds = 4")
                self.servers["A"].status = fault
                before = len(self.log)
                f.send("transport test")
                with self.assertRaises(TaskFailure) as err:
                    f.tick()
                self.assertNotIn(err.exception.code, ("rate_limit", "quota", "all_unavailable"))
                if fault == "stall":
                    self.assertEqual(err.exception.code, "timeout")
                self.assertGreater(len(self.log), before)
                self.assertEqual({r[0] for r in self.log[before:]}, {"A"})
                self.assertEqual(f.used, f.events)
                f.restart()
                f.tick()
                self.assertFalse(f.rows("SELECT * FROM approvals"))

