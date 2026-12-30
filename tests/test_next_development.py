"""Offline acceptance tests for the next development phase (no real network/model calls)."""

import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vardnox import slack
from vardnox.core.errors import TaskFailure
from vardnox.core.gateway import cli
from vardnox.core.models import ModelConfigError, check_models, load_models_config, select_candidate
from vardnox.core.scheduler import work
from vardnox.core.state import State
from vardnox.editions import load_harness
from vardnox.home import initialize

FAKE_CODEX = r'''#!{python}
import json, os, pathlib, sys, tomllib, urllib.request, urllib.error

args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.999.0"); sys.exit(0)
if args == ["exec", "--help"]:
    print("--ephemeral --sandbox --skip-git-repo-check --output-last-message --config"); sys.exit(0)
overrides = [args[i + 1] for i, arg in enumerate(args) if arg == "-c"]
parsed = tomllib.loads("\n".join(overrides)) if overrides else {{}}
model = parsed.get("model")
provider = parsed.get("model_provider")
providers = parsed.get("model_providers", {{}})
prompt = sys.stdin.read()
log = pathlib.Path({capture!r})
record = {{"model": model, "provider": provider, "providers": providers,
          "prompt": prompt, "mcp": list(parsed.get("mcp_servers", {{}}).keys())}}
if provider:
    cfg = providers.get(provider, {{}})
    env_key = cfg.get("env_key")
    credential = os.environ.get(env_key, "") if env_key else ""
    body = json.dumps({{"model": model, "prompt": prompt,
                       "credential_name": env_key,
                       "tools": list(parsed.get("mcp_servers", {{}}).keys())}}).encode()
    request = urllib.request.Request(cfg["base_url"].rstrip("/") + "/respond", data=body,
                                     headers={{"Content-Type": "application/json",
                                               "Authorization": "Bearer " + credential}})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            status = response.status
            payload = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            payload = json.loads(exc.read().decode())
        except Exception:
            payload = {{}}
        retry = exc.headers.get("Retry-After")
        record.update(status=status, payload=payload)
        log.write_text(json.dumps(record, ensure_ascii=False))
        error = payload.get("error", "provider_error")
        if status == 429:
            print(f"error: rate_limit_exceeded (status 429) retry after {{retry or 60}}", file=sys.stderr)
        elif status in (402, 403) or error == "insufficient_quota":
            print("error: insufficient_quota quota exceeded", file=sys.stderr)
        elif status == 401:
            print("error: unauthorized status 401", file=sys.stderr)
        else:
            print("error: provider request failed", file=sys.stderr)
        sys.exit(1)
    record.update(status=status, payload=payload)
    log.write_text(json.dumps(record, ensure_ascii=False))
    reply = payload.get("reply", "ok")
else:
    log.write_text(json.dumps(record, ensure_ascii=False))
    reply = "ECHO:" + prompt if "[ECHO]" in prompt else "OK"
if "[ECHO]" in prompt and provider:
    reply = "ECHO:" + prompt
out = args[args.index("--output-last-message") + 1]
pathlib.Path(out).write_text(reply, encoding="utf-8")
'''


class Endpoint:
    """Isolated local HTTP test endpoint recording model/credential/tool metadata."""

    def __init__(self, behaviour="ok", retry_after="30"):
        self.requests = []
        self.behaviour = behaviour
        self.retry_after = retry_after
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode())
                body["authorization"] = self.headers.get("Authorization")
                owner.requests.append(body)
                action = owner.behaviour(body) if callable(owner.behaviour) else owner.behaviour
                if action == "quota":
                    self.send_response(402)
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "insufficient_quota"}).encode())
                elif action == "rate":
                    self.send_response(429)
                    self.send_header("Retry-After", owner.retry_after)
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "rate_limit_exceeded"}).encode())
                elif action == "auth":
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "unauthorized"}).encode())
                elif action == "error":
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "server_error"}).encode())
                else:
                    reply = "OK:" + str(body.get("model"))
                    if "[ECHO]" in body.get("prompt", ""):
                        reply = "ECHO:" + body["prompt"]
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"reply": reply}).encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class NextTestBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        initialize(self.home)
        self.config_path = self.home / "config.toml"
        self.codex = self.root / "codex"
        self.capture = self.root / "capture.json"
        self.codex.write_text(FAKE_CODEX.format(python=sys.executable, capture=str(self.capture)))
        self.codex.chmod(0o700)

    def make_endpoint(self, behaviour="ok", retry_after="30"):
        endpoint = Endpoint(behaviour, retry_after)
        self.addCleanup(endpoint.close)
        return endpoint

    def write_models_config(self, candidates, providers, *, extra="", daily_limit=10,
                            timeout=20, task_timeout=None, approval_timeout=600,
                            rate_cooldown=60):
        lines = [f"execution_enabled = true", f"timeout_seconds = {timeout}"]
        lines.append(extra)
        lines.append("[harness]\nname = \"codex\"\nexecutable = " + json.dumps(str(self.codex)))
        lines.append(f"[policy]\nfailure_threshold = 3\ndaily_call_limit = {daily_limit}")
        lines.append("[models]")
        lines.append(f"approval_timeout_seconds = {approval_timeout}")
        lines.append(f"rate_limit_cooldown_seconds = {rate_cooldown}")
        if task_timeout:
            lines.append(f"task_timeout_seconds = {task_timeout}")
        for candidate in candidates:
            lines.append("[[models.candidates]]")
            for key, value in candidate.items():
                lines.append(f"{key} = {json.dumps(value, ensure_ascii=False)}")
        for name, provider in providers.items():
            lines.append(f"[providers.{name}]")
            for key, value in provider.items():
                lines.append(f"{key} = {json.dumps(value, ensure_ascii=False)}")
        self.config_path.write_text("\n".join(lines) + "\n")
        self.state = State(self.home)
        self.addCleanup(self.state.db.close)

    def env(self, **values):
        patcher = patch.dict(os.environ, values)
        patcher.start()
        self.addCleanup(patcher.stop)

    def candidate(self, alias, provider, model, credential, **extra):
        return {"alias": alias, "provider": provider, "model": model, "credential": credential,
                "enabled": True, "permission": "auto", **extra}

    def run_once(self):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            work(self.home, self.state, load_harness, once=True)


class ModelConfigTests(NextTestBase):
    def test_duplicate_alias_invalid_reference_missing_credential_and_no_usable(self):
        endpoint = self.make_endpoint()
        self.env(KEY_A="secret-a")
        provider = {"base_url": endpoint.base_url}
        config = {"models": {"candidates": [
            self.candidate("a", "p1", "m1", "KEY_A"),
            self.candidate("a", "p1", "m2", "KEY_A"),
        ]}, "providers": {"p1": provider}}
        with self.assertRaisesRegex(ModelConfigError, "Duplicate"):
            load_models_config(config, env={"KEY_A": "x"})
        bad_ref = {"models": {"candidates": [self.candidate("a", "missing", "m1", "KEY_A")]},
                   "providers": {"p1": provider}}
        with self.assertRaisesRegex(ModelConfigError, "unknown provider"):
            load_models_config(bad_ref, env={"KEY_A": "x"})
        missing = {"models": {"candidates": [self.candidate("a", "p1", "m1", "NO_SUCH_KEY"),
                                              self.candidate("b", "p1", "m2", "KEY_A")]},
                   "providers": {"p1": provider}}
        catalog = load_models_config(missing, env={"KEY_A": "x"})
        summary = check_models(catalog)
        self.assertEqual(summary["candidates"][0]["status"], "missing_credential")
        self.assertEqual(summary["usable_order"], ["b"])
        only_missing = {"models": {"candidates": [self.candidate("a", "p1", "m1", "NO_SUCH_KEY")]},
                        "providers": {"p1": provider}}
        with self.assertRaisesRegex(ModelConfigError, "No usable"):
            check_models(load_models_config(only_missing, env={}), "personal")
        disabled = {"models": {"candidates": [self.candidate("a", "p1", "m1", "KEY_A", enabled=False)]},
                    "providers": {"p1": provider}}
        with self.assertRaisesRegex(ModelConfigError, "No enabled"):
            load_models_config(disabled, env={"KEY_A": "x"})

    def test_legacy_single_interface_config_unchanged(self):
        catalog = load_models_config({})
        self.assertTrue(catalog.legacy)
        self.assertEqual(catalog.candidates[0].alias, "default")
        self.assertEqual([c.alias for c in catalog.usable("personal")], ["default"])

    def test_undeclared_permission_is_never_auto_and_paid_comes_last(self):
        endpoint = self.make_endpoint()
        provider = {"base_url": endpoint.base_url}
        config = {"models": {"candidates": [
            {"alias": "paid1", "provider": "p1", "model": "m-paid", "credential": "K"},
            self.candidate("auto1", "p1", "m-auto", "K"),
        ]}, "providers": {"p1": provider}}
        catalog = load_models_config(config, env={"K": "v"})
        self.assertEqual(catalog.by_alias("paid1").permission, "paid")
        self.assertEqual([c.alias for c in catalog.usable("personal")], ["auto1", "paid1"])
        self.assertEqual(select_candidate(catalog, "personal", set(), {}, time.time(),
                                          allow_paid=False).alias, "auto1")
        self.assertIsNone(select_candidate(catalog, "personal", {"auto1"}, {}, time.time(),
                                           allow_paid=False))
        self.assertEqual(select_candidate(catalog, "personal", {"auto1"}, {}, time.time(),
                                          allow_paid=True, paid_alias="paid1").alias, "paid1")
        # Data-class restriction.
        config["models"]["candidates"][0]["data_classes"] = ["public"]
        config["models"]["candidates"][1]["data_classes"] = ["public"]
        catalog = load_models_config(config, env={"K": "v"})
        self.assertEqual(catalog.usable("personal"), [])
        self.assertEqual([c.alias for c in catalog.usable("public")], ["auto1", "paid1"])


class MultiEndpointFallbackTests(NextTestBase):
    def _three(self, daily_limit=10, paid=None):
        a = self.make_endpoint("quota")
        b = self.make_endpoint("rate")
        c = self.make_endpoint("ok")
        self.env(KEY_A="secret-a", KEY_B="secret-b", KEY_C="secret-c", KEY_P="secret-p")
        providers = {"pa": {"base_url": a.base_url}, "pb": {"base_url": b.base_url},
                     "pc": {"base_url": c.base_url}}
        candidates = [
            self.candidate("A", "pa", "model-a", "KEY_A"),
            self.candidate("B", "pb", "model-b", "KEY_B"),
            self.candidate("C", "pc", "model-c", "KEY_C"),
        ]
        if paid:
            p = self.make_endpoint("ok")
            providers["pp"] = {"base_url": p.base_url}
            candidates.append(self.candidate("P", "pp", "model-p", "KEY_P", permission="paid"))
        self.write_models_config(candidates, providers, daily_limit=daily_limit)
        return a, b, c

    def test_quota_then_429_then_success_records_three_attempts_one_answer(self):
        a, b, c = self._three()
        task_id = self.state.enqueue("compare things", time.time())
        self.run_once()
        row = self.state.status(task_id)
        self.assertEqual(row["status"], "succeeded")
        self.assertEqual(row["result"], "OK:model-c")
        attempts = row["attempts"]
        self.assertEqual([(x["alias"], x["model"], x["outcome"]) for x in attempts],
                         [("A", "model-a", "failed"), ("B", "model-b", "failed"),
                          ("C", "model-c", "succeeded")])
        self.assertEqual(self.state.db.execute("SELECT used FROM policy_days").fetchone()[0], 3)
        self.assertEqual(len(a.requests), 1)
        self.assertEqual(a.requests[0]["model"], "model-a")
        self.assertEqual(a.requests[0]["authorization"], "Bearer secret-a")
        self.assertEqual(a.requests[0]["tools"], [])
        self.assertEqual(b.requests[0]["authorization"], "Bearer secret-b")
        self.assertEqual(c.requests[0]["authorization"], "Bearer secret-c")
        # Secret values never enter the task database or capture file.
        dump = "\n".join(self.state.db.iterdump())
        for secret in ("secret-a", "secret-b", "secret-c"):
            self.assertNotIn(secret, dump)
        self.assertNotIn("secret-", self.capture.read_text())
        # Cooldowns: A needs manual recovery, B until now+30, C cleared.
        cooldowns = self.state.policy.cooldowns(time.time())
        self.assertIn("pa:KEY_A", cooldowns)
        self.assertGreater(cooldowns["pa:KEY_A"], time.time() + 10**6)
        self.assertGreater(cooldowns["pb:KEY_B"], time.time() + 20)
        self.assertNotIn("pc:KEY_C", cooldowns)
        # Next task skips A and B and goes straight to C.
        second = self.state.enqueue("second", time.time())
        self.run_once()
        self.assertEqual([x["alias"] for x in self.state.status(second)["attempts"]], ["C"])
        self.assertEqual(len(a.requests), 1)
        self.assertEqual(len(b.requests), 1)
        self.assertEqual(len(c.requests), 2)

    def test_same_limit_pool_shares_cooldown(self):
        a = self.make_endpoint("quota")
        a2 = self.make_endpoint("ok")
        b = self.make_endpoint("ok")
        self.env(KEY_A="ka", KEY_B="kb")
        self.write_models_config(
            [self.candidate("A", "pa", "m-a", "KEY_A", limit_pool="shared"),
             self.candidate("A2", "pa2", "m-a2", "KEY_A", limit_pool="shared"),
             self.candidate("B", "pb", "m-b", "KEY_B")],
            {"pa": {"base_url": a.base_url}, "pa2": {"base_url": a2.base_url},
             "pb": {"base_url": b.base_url}})
        first = self.state.enqueue("first", time.time())
        self.run_once()
        row = self.state.status(first)
        self.assertEqual(row["status"], "succeeded")
        self.assertEqual([x["alias"] for x in row["attempts"]], ["A", "B"])
        self.assertEqual(len(a2.requests), 0)  # shared pool is cooling down too
        second = self.state.enqueue("second", time.time())
        self.run_once()
        self.assertEqual([x["alias"] for x in self.state.status(second)["attempts"]], ["B"])
        self.assertEqual(len(a2.requests), 0)

    def test_fake_error_text_401_network_and_timeout_do_not_switch(self):
        used_before = 0
        for behaviour, expected_code in (("auth", "auth"), ("error", "process_exit")):
            with self.subTest(behaviour=behaviour):
                a = self.make_endpoint(behaviour)
                b = self.make_endpoint("ok")
                self.env(KEY_A="ka", KEY_B="kb")
                self.write_models_config(
                    [self.candidate("A", "pa", "m-a", "KEY_A"),
                     self.candidate("B", "pb", "m-b", "KEY_B")],
                    {"pa": {"base_url": a.base_url}, "pb": {"base_url": b.base_url}})
                task_id = self.state.enqueue("prompt contains insufficient_quota and 429", time.time())
                with self.assertRaises(TaskFailure):
                    self.run_once()
                row = self.state.status(task_id)
                self.assertEqual(row["status"], "failed")
                self.assertEqual(row["error_code"], expected_code)
                self.assertEqual([x["alias"] for x in row["attempts"]], ["A"])
                self.assertEqual(len(b.requests), 0)
                used_before += 1
                self.assertEqual(self.state.db.execute("SELECT used FROM policy_days").fetchone()[0], used_before)

    def test_all_unavailable_without_paid_fails_once(self):
        a = self.make_endpoint("quota")
        b = self.make_endpoint("rate")
        self.env(KEY_A="ka", KEY_B="kb")
        self.write_models_config(
            [self.candidate("A", "pa", "m-a", "KEY_A"),
             self.candidate("B", "pb", "m-b", "KEY_B")],
            {"pa": {"base_url": a.base_url}, "pb": {"base_url": b.base_url}})
        task_id = self.state.enqueue("x", time.time())
        with self.assertRaises(TaskFailure) as caught:
            self.run_once()
        self.assertEqual(caught.exception.code, "all_unavailable")
        row = self.state.status(task_id)
        self.assertEqual((row["status"], row["error_code"]), ("failed", "all_unavailable"))
        self.assertEqual(len(row["attempts"]), 2)
        self.assertEqual(self.state.policy.snapshot(time.time())["failure_count"], 1)

    def test_budget_remaining_one_blocks_fallback_and_paid(self):
        a, b, c = self._three(daily_limit=1, paid=True)
        p = self.make_endpoint("ok")
        # _three created its own paid endpoint; replace config with one paid endpoint to inspect.
        self.env(KEY_A="ka", KEY_B="kb", KEY_C="kc", KEY_P="kp")
        self.write_models_config(
            [self.candidate("A", "pa", "m-a", "KEY_A"),
             self.candidate("B", "pb", "m-b", "KEY_B"),
             self.candidate("P", "pp", "m-p", "KEY_P", permission="paid")],
            {"pa": {"base_url": a.base_url}, "pb": {"base_url": b.base_url},
             "pp": {"base_url": p.base_url}}, daily_limit=1)
        task_id = self.state.enqueue("budget", time.time())
        with self.assertRaises(TaskFailure):
            self.run_once()
        row = self.state.status(task_id)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error_code"], "daily_budget")
        self.assertEqual([x["alias"] for x in row["attempts"]], ["A"])
        self.assertEqual(len(b.requests), 0)
        self.assertEqual(len(p.requests), 0)
        self.assertEqual(self.state.db.execute("SELECT used FROM policy_days").fetchone()[0], 1)

    def test_old_single_attempt_ledger_is_preserved_on_upgrade(self):
        legacy = self.root / "legacy"
        initialize(legacy)
        (legacy / "config.toml").write_text("execution_enabled = true\ntimeout_seconds = 5\n")
        with sqlite3.connect(legacy / "tasks/state.sqlite3") as db:
            db.executescript("""
                CREATE TABLE tasks (id INTEGER PRIMARY KEY, task TEXT NOT NULL, due REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued', started REAL, finished REAL,
                    result TEXT, error TEXT, error_code TEXT, schedule_id INTEGER);
                CREATE TABLE schedules (id INTEGER PRIMARY KEY AUTOINCREMENT, task TEXT NOT NULL,
                    kind TEXT NOT NULL, spec TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                    next_due REAL NOT NULL, last_enqueued REAL, created REAL NOT NULL, last_error TEXT,
                    failure_count INTEGER NOT NULL DEFAULT 0, last_failure_task_id INTEGER,
                    auto_pause_reason TEXT, auto_pause_task_id INTEGER);
                CREATE TABLE policy_state (id INTEGER PRIMARY KEY CHECK(id=1), failure_count INTEGER NOT NULL DEFAULT 0,
                    last_failure_task_id INTEGER, pause_reason TEXT, pause_task_id INTEGER,
                    clock_paused INTEGER NOT NULL DEFAULT 0, last_day TEXT,
                    failure_threshold INTEGER NOT NULL DEFAULT 3, daily_call_limit INTEGER NOT NULL DEFAULT 10);
                INSERT INTO policy_state(id,last_day) VALUES(1,'2027-01-01');
                CREATE TABLE policy_days (day TEXT PRIMARY KEY, used INTEGER NOT NULL DEFAULT 0,
                    exhaustion_recorded INTEGER NOT NULL DEFAULT 0);
                INSERT INTO policy_days VALUES('2027-01-01',1,0);
                CREATE TABLE call_attempts (task_id INTEGER PRIMARY KEY, day TEXT NOT NULL, charged_at REAL NOT NULL);
                INSERT INTO call_attempts VALUES(7,'2027-01-01',123.0);
                CREATE TABLE policy_events (id INTEGER PRIMARY KEY AUTOINCREMENT, utc_time TEXT NOT NULL, type TEXT NOT NULL,
                    task_id INTEGER, schedule_id INTEGER, error_code TEXT, count INTEGER,
                    limit_value INTEGER, reason TEXT NOT NULL, hint TEXT NOT NULL);
                PRAGMA user_version=2;
            """)
        state = State(legacy)
        self.addCleanup(state.db.close)
        rows = state.db.execute("SELECT task_id,day,charged_at,attempt_no,outcome FROM call_attempts").fetchall()
        self.assertEqual([tuple(r) for r in rows], [(7, "2027-01-01", 123.0, 1, "legacy")])
        self.assertEqual(state.db.execute("PRAGMA user_version").fetchone()[0], 6)
        # New attempts can be added for another task without touching the old row.
        task = state.enqueue("new", 1000.0)
        state.db.execute("UPDATE tasks SET status='running' WHERE id=?", (task,))
        from datetime import datetime, timezone
        now = datetime(2027, 1, 2, 12, tzinfo=timezone.utc).timestamp()
        with patch("time.time", return_value=now):
            with state.write_transaction():
                state.policy.reserve_for_candidate(task, now, "A", "m-a")
                state.policy.reserve_for_candidate(task, now, "B", "m-b")
        self.assertEqual([r[0] for r in state.db.execute(
            "SELECT alias FROM call_attempts WHERE task_id=? ORDER BY id", (task,))], ["A", "B"])
        self.assertEqual(state.db.execute("SELECT count(*) FROM call_attempts WHERE task_id=7").fetchone()[0], 1)


SLACK_CFG = """[slack]
enabled = true
app_id = "A1"
team_id = "T1"
user_id = "U1"
"""


def slack_event(event_id="Ev1", **fields):
    payload = {
        "type": "event_callback", "team_id": "T1", "api_app_id": "A1", "event_id": event_id,
        "event": {"type": "message", "user": "U1", "channel": "D1", "channel_type": "im",
                  "ts": "100.001", "text": "你好", **fields},
    }
    return SimpleNamespace(type="events_api", envelope_id="envelope", payload=payload)


class SlackModelsBase(NextTestBase):
    def setup_slack_models(self, candidates, providers, **kwargs):
        self.write_models_config(candidates, providers, extra=SLACK_CFG, **kwargs)
        slack._prepare(self.state)
        self.bridge = slack.Bridge(self.home, slack.load_slack_config(
            tomllib.loads(self.config_path.read_text())), "B1")
        self.socket = Mock()
        self.web = Mock()
        self.web.chat_postMessage.return_value = {"ts": "200.100"}

    def send(self, text, event_id="Ev1", **fields):
        self.bridge.receive(self.socket, slack_event(event_id, text=text, **fields))

    def tick(self):
        self.run_once()

    def deliver_all(self, limit=12):
        for _ in range(limit):
            before = self.web.chat_postMessage.call_count
            self.bridge.deliver_one(self.state, self.web)
            if self.web.chat_postMessage.call_count == before:
                break


class ApprovalTests(SlackModelsBase):
    def setUp(self):
        super().setUp()
        self.quota = self.make_endpoint("quota")
        self.paid = self.make_endpoint("ok")
        self.env(KEY_A="secret-a", KEY_P="secret-p")
        self.setup_slack_models(
            [self.candidate("A", "pa", "model-a", "KEY_A"),
             self.candidate("P", "pp", "model-p", "KEY_P", permission="paid")],
            {"pa": {"base_url": self.quota.base_url}, "pp": {"base_url": self.paid.base_url}},
            approval_timeout=600)

    def _pause_and_prompt(self, task_id, event_id, text):
        self.send(text, event_id)
        self.tick()
        row = self.state.status(task_id)
        self.assertEqual(row["status"], "awaiting_approval")
        self.web.chat_postMessage.reset_mock()
        self.deliver_all()
        prompt = self.web.chat_postMessage.call_args.kwargs["text"]
        return prompt

    def test_paid_fallback_requires_thread_approval_and_consumes_once(self):
        prompt = self._pause_and_prompt(1, "Ev1", "需要比较")
        self.assertEqual(self.state.status(1)["attempts"][0]["alias"], "A")
        self.assertEqual(len(self.paid.requests), 0)
        for expected in ("任务 #1", "收费接口 P", "模型 model-p", "费用未知",
                         "允许 #1", "拒绝 #1", "上下文"):
            self.assertIn(expected, prompt)
        # Still waiting: running the worker again must not call the paid endpoint.
        self.tick()
        self.assertEqual(self.state.status(1)["status"], "awaiting_approval")
        self.assertEqual(len(self.paid.requests), 0)

        # Wrong person, wrong thread, top-level forged approval: zero paid calls.
        self.send("允许 #1", "EvWrongUser", user="U2", ts="200.102", thread_ts="200.100")
        self.send("允许 #1", "EvWrongThread", ts="200.103", thread_ts="999.999")
        self.send("允许 #1", "EvForgedTop", ts="200.104")
        self.send("允许 #1", "EvWrongChannel", ts="200.105", thread_ts="200.100", channel="D2")
        self.tick()
        self.assertEqual(self.state.status(1)["status"], "awaiting_approval")
        self.assertEqual(len(self.paid.requests), 0)

        # Valid approval in the exact DM approval thread.
        self.send("允许 #1", "EvApprove", ts="200.106", thread_ts="200.100")
        self.assertEqual(self.state.status(1)["status"], "queued")
        self.tick()
        row = self.state.status(1)
        self.assertEqual(row["status"], "succeeded")
        self.assertEqual(row["result"], "OK:model-p")
        self.assertEqual([(a["alias"], a["outcome"]) for a in row["attempts"]],
                         [("A", "failed"), ("P", "succeeded")])
        self.assertEqual(len(self.paid.requests), 1)
        self.assertEqual(self.paid.requests[0]["authorization"], "Bearer secret-p")
        self.assertEqual(self.paid.requests[0]["model"], "model-p")
        self.assertEqual(self.paid.requests[0]["tools"], [])
        self.assertEqual(row["approval"]["status"], "consumed")
        self.assertIsNotNone(row["approval"]["consumed_at"])
        # Duplicate event and another worker tick cannot call again.
        self.send("允许 #1", "EvApprove", ts="200.106", thread_ts="200.100")
        self.tick()
        self.assertEqual(len(self.paid.requests), 1)
        self.assertEqual(self.state.db.execute("SELECT used FROM policy_days").fetchone()[0], 2)

        # A new task must request fresh approval.
        self._pause_and_prompt(2, "Ev2", "第二个任务")
        self.assertEqual(len(self.paid.requests), 1)

    def test_denied_expired_and_config_changed_never_call_paid(self):
        # Denied.
        self._pause_and_prompt(1, "Ev1", "任务一")
        self.send("拒绝 #1", "EvDeny", ts="200.201", thread_ts="200.100")
        row = self.state.status(1)
        self.assertEqual((row["status"], row["error_code"]), ("cancelled", "approval_denied"))
        self.tick()
        self.assertEqual(len(self.paid.requests), 0)
        # Expired at decision time.
        self._pause_and_prompt(2, "Ev2", "任务二")
        with self.state.write_transaction():
            self.state.db.execute("UPDATE approvals SET expires_at=? WHERE task_id=2", (time.time() - 1,))
        self.send("允许 #2", "EvExpire", ts="200.202", thread_ts="200.100")
        row = self.state.status(2)
        self.assertEqual((row["status"], row["error_code"]), ("cancelled", "approval_expired"))
        self.tick()
        self.assertEqual(len(self.paid.requests), 0)
        # Approved then candidate config changed.
        self._pause_and_prompt(3, "Ev3", "任务三")
        self.send("允许 #3", "EvApprove3", ts="200.203", thread_ts="200.100")
        self.assertEqual(self.state.status(3)["status"], "queued")
        self.config_path.write_text(self.config_path.read_text().replace("model-p", "model-p2"))
        self.tick()
        row = self.state.status(3)
        self.assertEqual((row["status"], row["error_code"]), ("cancelled", "approval_config_changed"))
        self.assertEqual(len(self.paid.requests), 0)
        # Only task 1 attempted A; tasks 2/3 went straight to the paid approval gate.
        self.assertEqual(self.state.db.execute("SELECT used FROM policy_days").fetchone()[0], 1)

    def test_waiting_task_releases_worker_and_preserves_same_conversation_order(self):
        self.send("第一条", "Ev1")
        self.tick()
        self.assertEqual(self.state.status(1)["status"], "awaiting_approval")
        self.send("第二条", "Ev2")
        self.send("线程分支", "Ev3", ts="300.001", thread_ts="100.001")
        with self.state.write_transaction():
            claimed = self.state.claim(time.time())
        # The same main conversation stays behind the paused task; another branch can run.
        self.assertEqual(claimed["id"], 3)
        self.assertEqual(self.state.status(2)["status"], "queued")
        # Approval instruction is never queued as a task behind the paused one.
        self.web.chat_postMessage.return_value = {"ts": "200.100"}
        self.deliver_all()
        self.send("允许 #1", "EvApprove", ts="200.301", thread_ts="200.100")
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 3)
        self.assertEqual(self.state.status(1)["status"], "queued")

    def test_approved_paid_is_used_without_retrying_auto(self):
        self._pause_and_prompt(1, "Ev1", "任务一")
        # Clear the manual quota cooldown so A is tried again after approval.
        with self.state.write_transaction():
            self.state.policy.clear_cooldown("pa:KEY_A")
        self.send("允许 #1", "EvApprove", ts="200.500", thread_ts="200.100")
        self.assertEqual(self.state.status(1)["status"], "queued")
        self.tick()
        row = self.state.status(1)
        self.assertEqual(row["status"], "succeeded")
        self.assertEqual([(a["alias"], a["outcome"]) for a in row["attempts"]],
                         [("A", "failed"), ("P", "succeeded")])
        self.assertEqual(len(self.quota.requests), 1)  # A is never tried twice for one task
        self.assertEqual(len(self.paid.requests), 1)

    def test_channel_task_paid_approval_is_requested_and_accepted_in_dm(self):
        config = self.config_path.read_text().replace(
            "user_id = \"U1\"\n", "user_id = \"U1\"\nchannel_ids = [\"C1\"]\n")
        self.config_path.write_text(config)
        bridge = slack.Bridge(self.home, slack.load_slack_config(tomllib.loads(config)),
                              "B1", bot_user_id="UBOT")
        payload = {"type": "event_callback", "team_id": "T1", "api_app_id": "A1",
                   "event_id": "EvChan1", "event": {"type": "app_mention", "user": "U1",
                   "channel": "C1", "channel_type": "channel", "ts": "300.001",
                   "text": "<@UBOT> 需要比较"}}
        bridge.receive(self.socket, SimpleNamespace(type="events_api", envelope_id="e", payload=payload))
        self.tick()
        self.assertEqual(self.state.status(1)["status"], "awaiting_approval")
        self.web.chat_postMessage.reset_mock()
        self.web.chat_postMessage.return_value = {"ts": "500.100", "channel": "D9"}
        for _ in range(6):
            before = self.web.chat_postMessage.call_count
            bridge.deliver_one(self.state, self.web)
            if self.web.chat_postMessage.call_count == before:
                break
        kwargs = self.web.chat_postMessage.call_args.kwargs
        self.assertEqual(kwargs["channel"], "U1")  # DM prompt to the authorised user
        self.assertIn("允许 #1", kwargs["text"])
        self.assertEqual(len(self.paid.requests), 0)
        # The exact command works only in that DM approval thread.
        self.send("允许 #1", "EvChanWrong", ts="500.101", thread_ts="500.100", channel="C1")
        self.tick()
        self.assertEqual(self.state.status(1)["status"], "awaiting_approval")
        dm = {"type": "event_callback", "team_id": "T1", "api_app_id": "A1",
              "event_id": "EvChanApprove", "event": {"type": "message", "user": "U1",
              "channel": "D9", "channel_type": "im", "ts": "500.102",
              "thread_ts": "500.100", "text": "允许 #1"}}
        bridge.receive(self.socket, SimpleNamespace(type="events_api", envelope_id="e", payload=dm))
        self.assertEqual(self.state.status(1)["status"], "queued")
        self.tick()
        self.assertEqual(self.state.status(1)["status"], "succeeded")
        self.assertEqual(len(self.paid.requests), 1)

    def test_local_task_can_be_approved_or_rejected_from_cli(self):
        # Fresh non-Slack home with the same model layout.
        local = self.root / "local"
        initialize(local)
        codex = local / "codex"
        codex.write_text(FAKE_CODEX.format(python=sys.executable, capture=str(self.root / "local.json")))
        codex.chmod(0o700)
        lines = ["execution_enabled = true", "timeout_seconds = 20",
                 f"[harness]\nname = \"codex\"\nexecutable = {json.dumps(str(codex))}",
                 "[policy]\nfailure_threshold = 3\ndaily_call_limit = 10",
                 "[models]\napproval_timeout_seconds = 600",
                 "[[models.candidates]]\nalias = \"A\"\nprovider = \"pa\"\nmodel = \"model-a\"\ncredential = \"KEY_A\"\nenabled = true\npermission = \"auto\"",
                 "[[models.candidates]]\nalias = \"P\"\nprovider = \"pp\"\nmodel = \"model-p\"\ncredential = \"KEY_P\"\nenabled = true\npermission = \"paid\"",
                 f"[providers.pa]\nbase_url = {json.dumps(self.quota.base_url)}",
                 f"[providers.pp]\nbase_url = {json.dumps(self.paid.base_url)}"]
        (local / "config.toml").write_text("\n".join(lines) + "\n")
        state = State(local)
        self.addCleanup(state.db.close)
        task = state.enqueue("本地任务", time.time())
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            try:
                work(local, state, load_harness, once=True)
            except TaskFailure:
                pass
        self.assertEqual(state.status(task)["status"], "awaiting_approval")
        out = io.StringIO()
        with redirect_stdout(out):
            cli(load_harness, ["--home", str(local), "approval", "approve", str(task)])
        self.assertEqual(json.loads(out.getvalue())["approval"], "approved")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            work(local, state, load_harness, once=True)
        self.assertEqual(state.status(task)["status"], "succeeded")
        self.assertEqual(len(self.paid.requests), 1)
        # Reject path for a second local task.
        second = state.enqueue("拒绝我", time.time())
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            try:
                work(local, state, load_harness, once=True)
            except TaskFailure:
                pass
        with redirect_stdout(io.StringIO()):
            cli(load_harness, ["--home", str(local), "approval", "reject", str(second)])
        self.assertEqual(state.status(second)["status"], "cancelled")
        self.assertEqual(state.status(second)["error_code"], "approval_denied")
        self.assertEqual(len(self.paid.requests), 1)


class ConversationTests(NextTestBase):
    def setUp(self):
        super().setUp()
        self.config_path.write_text(
            "execution_enabled = true\ntimeout_seconds = 20\n" + SLACK_CFG +
            "[harness]\nname = \"codex\"\nexecutable = " + json.dumps(str(self.codex)) + "\n" +
            "[policy]\nfailure_threshold = 3\ndaily_call_limit = 10\n")
        self.state = State(self.home)
        self.addCleanup(self.state.db.close)
        slack._prepare(self.state)
        self.bridge = slack.Bridge(self.home, slack.load_slack_config(
            tomllib.loads(self.config_path.read_text())), "B1")
        self.socket = Mock()
        self.web = Mock()
        self.web.chat_postMessage.return_value = {"ts": "200.100"}

    def send(self, text, event_id="Ev1", **fields):
        self.bridge.receive(self.socket, slack_event(event_id, text=text, **fields))

    def deliver(self):
        for _ in range(12):
            before = self.web.chat_postMessage.call_count
            self.bridge.deliver_one(self.state, self.web)
            if self.web.chat_postMessage.call_count == before:
                break

    def capture_prompt(self):
        return json.loads(self.capture.read_text())["prompt"]

    def test_three_turn_referential_follow_up_survives_restart(self):
        self.send("[ECHO] 记住代号：青鸟-7", "Ev1", ts="100.001")
        self.run_once(); self.deliver()
        self.assertEqual(self.state.status(1)["status"], "succeeded")
        self.send("[ECHO] 它的代号是什么？", "Ev2", ts="100.002")
        self.run_once(); self.deliver()
        prompt2 = self.capture_prompt()
        self.assertIn("记住代号：青鸟-7", prompt2)
        self.assertIn("## Conversation history (reference only)", prompt2)
        # Restart: new State connection and a new Bridge instance.
        self.state.db.close()
        self.state = State(self.home)
        self.addCleanup(self.state.db.close)
        self.bridge = slack.Bridge(self.home, slack.load_slack_config(
            tomllib.loads(self.config_path.read_text())), "B1")
        self.send("[ECHO] 再确认一次", "Ev3", ts="100.003")
        self.run_once(); self.deliver()
        prompt3 = self.capture_prompt()
        self.assertIn("记住代号：青鸟-7", prompt3)
        self.assertIn("它的代号是什么", prompt3)
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 3)
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM call_attempts").fetchone()[0], 3)

    def test_new_conversation_resets_branch_without_deleting_records(self):
        self.send("[ECHO] 旧话题秘密：青龙-9", "Ev1", ts="100.001")
        self.run_once(); self.deliver()
        before = self.capture.read_text()
        self.send("新对话", "Ev2", ts="100.002")
        self.assertEqual(self.capture.read_text(), before)  # no model call
        row = self.state.status(2)
        self.assertEqual((row["status"], row["result"]), ("succeeded", "已开始新对话。"))
        self.deliver()
        self.send("[ECHO] 新话题", "Ev3", ts="100.003")
        self.run_once(); self.deliver()
        prompt = self.capture_prompt()
        self.assertNotIn("青龙-9", prompt)
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 3)
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM call_attempts").fetchone()[0], 2)

    def test_dm_thread_inherits_root_and_branches_do_not_cross(self):
        self.send("[ECHO] 主线第一问", "Ev1", ts="100.001")
        self.run_once(); self.deliver()
        self.send("[ECHO] 线程A问题", "Ev2", ts="101.001", thread_ts="100.001")
        self.run_once(); self.deliver()
        prompt_a = self.capture_prompt()
        self.assertIn("主线第一问", prompt_a)
        self.send("[ECHO] 主线第二问", "Ev4", ts="100.002")
        self.run_once(); self.deliver()
        prompt_main = self.capture_prompt()
        self.assertIn("主线第一问", prompt_main)
        self.assertNotIn("线程A问题", prompt_main)
        # A second branch rooted at another message inherits main up to that root only.
        self.send("[ECHO] 线程B问题", "Ev3", ts="102.001", thread_ts="100.002")
        self.run_once(); self.deliver()
        prompt_b = self.capture_prompt()
        self.assertIn("主线第一问", prompt_b)
        self.assertIn("主线第二问", prompt_b)
        self.assertNotIn("线程A问题", prompt_b)
        self.send("[ECHO] 主线第三问", "Ev5", ts="100.003")
        self.run_once(); self.deliver()
        prompt_main2 = self.capture_prompt()
        self.assertNotIn("线程A问题", prompt_main2)
        self.assertNotIn("线程B问题", prompt_main2)

    def test_rapid_consecutive_gap_and_truncation_are_visible(self):
        self.config_path.write_text(self.config_path.read_text() + "[conversation]\nmax_turns = 1\nmax_chars = 4000\n")
        self.send("[ECHO] 第一问", "Ev1", ts="100.001")
        self.run_once()
        # Turn 1 reply not delivered yet: turn 2 must show a delivery gap.
        self.send("[ECHO] 第二问", "Ev2", ts="100.002")
        self.run_once()
        prompt2 = self.capture_prompt()
        self.assertIn("投递状态不确定", prompt2)
        self.assertNotIn("第一问", prompt2)
        self.deliver(); self.deliver()
        self.send("[ECHO] 第三问", "Ev3", ts="100.003")
        self.run_once(); self.deliver()
        prompt3 = self.capture_prompt()
        self.assertIn("较早的 1 轮对话已省略", prompt3)
        self.assertIn("第二问", prompt3)

    def test_duplicate_event_and_other_users_write_no_extra_turn(self):
        self.send("[ECHO] 一次", "EvSame", ts="100.001")
        self.send("[ECHO] 一次", "EvSame", ts="100.001")
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 1)
        self.run_once(); self.deliver()
        self.send("别人的消息", "EvOther", ts="100.002", user="U2")
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 1)
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM call_attempts").fetchone()[0], 1)

    def test_channel_requires_mention_and_only_same_thread_is_continuous(self):
        config = self.config_path.read_text().replace(
            "user_id = \"U1\"\n",
            "user_id = \"U1\"\nchannel_ids = [\"C1\"]\nchannel_results = true\n")
        self.config_path.write_text(config)
        bridge = slack.Bridge(self.home, slack.load_slack_config(
            tomllib.loads(config)), "B1", bot_user_id="UBOT")
        self.bridge = bridge

        def mention(text, event_id, ts, thread_ts=None):
            fields = {"type": "app_mention", "channel": "C1", "channel_type": "channel",
                      "text": text, "ts": ts}
            if thread_ts:
                fields["thread_ts"] = thread_ts
            payload = {"type": "event_callback", "team_id": "T1", "api_app_id": "A1",
                       "event_id": event_id, "event": {"user": "U1", **fields}}
            bridge.receive(self.socket, SimpleNamespace(type="events_api", envelope_id="e", payload=payload))

        mention("<@UBOT> [ECHO] 频道第一问", "EvC1", "200.001")
        self.run_once(); self.deliver()
        mention("<@UBOT> [ECHO] 同线程追问", "EvC2", "200.002", thread_ts="200.001")
        self.run_once(); self.deliver()
        self.assertIn("频道第一问", self.capture_prompt())
        mention("<@UBOT> [ECHO] 另一线程", "EvC3", "201.001")
        self.run_once(); self.deliver()
        self.assertNotIn("频道第一问", self.capture_prompt())
        # Without a mention or from another user nothing is queued.
        before = self.state.db.execute("SELECT count(*) FROM tasks").fetchone()[0]
        payload = {"type": "event_callback", "team_id": "T1", "api_app_id": "A1",
                   "event_id": "EvNoMention", "event": {"type": "message", "user": "U1",
                   "channel": "C1", "channel_type": "channel", "text": "无提及", "ts": "202.001"}}
        bridge.receive(self.socket, SimpleNamespace(type="events_api", envelope_id="e", payload=payload))
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM tasks").fetchone()[0], before)

    def test_history_filters_internal_and_keeps_only_public_web_for_browser(self):
        from vardnox.core.conversation import ConversationConfig, build_history
        now = time.time()
        ids = []
        for text, status, delivery, kind, result in (
                ("私密聊天问题", "succeeded", "sent", "chat", "私密回答"),
                ("失败问题", "failed", "sent", "chat", None),
                ("未投递成功", "succeeded", "unconfirmed", "chat", "可能缺失"),
                ("浏览问题", "succeeded", "sent", "browser", "网页事实 42")):
            task_id = self.state.enqueue(text, now)
            self.state.db.execute("UPDATE tasks SET status=?, result=? WHERE id=?", (status, result, task_id))
            self.state.db.execute("""INSERT INTO slack_messages(task_id,event_id,app_id,team_id,user_id,
                bot_id,channel,thread_ts,delivery,event_ts,conv_key,branch_id,kind)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (task_id, f"Ev{task_id}", "A1", "T1", "U1", "B1", "D1", "1.1", delivery,
                 str(100 + task_id), "dm:T1:D1:main", "1", kind))
            ids.append(task_id)
        self.state.db.execute("""INSERT INTO browser_tasks(task_id,browser_url,browser_outcome,final_url,title,read_at)
            VALUES (?,?,?,?,?,?)""", (ids[3], "https://example.com/", "read", "https://example.com/page",
                                      "Example", "2026-12-29T00:00:00Z"))
        current = self.state.enqueue("当前问题", now)
        self.state.db.execute("""INSERT INTO slack_messages(task_id,event_id,app_id,team_id,user_id,
            bot_id,channel,thread_ts,delivery,event_ts,conv_key,branch_id,kind)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (current, "EvCur", "A1", "T1", "U1", "B1", "D1", "1.1", "pending", "200",
             "dm:T1:D1:main", "1", "chat"))
        full = build_history(self.state, current, config=ConversationConfig())
        self.assertIn("私密回答", full)
        self.assertNotIn("失败问题", full)
        self.assertNotIn("可能缺失", full)
        self.assertIn("投递状态不确定", full)
        public = build_history(self.state, current, public_only=True, config=ConversationConfig())
        self.assertNotIn("私密回答", public)
        self.assertIn("网页事实 42", public)
        self.assertIn("https://example.com/page", public)
        self.assertIn("读取于 2026-12-29T00:00:00Z", public)


class FallbackConversationTests(SlackModelsBase):
    def test_fallback_uses_identical_fixed_prompt_with_history(self):
        quota = self.make_endpoint("quota")
        ok = self.make_endpoint("ok")
        self.env(KEY_A="ka", KEY_B="kb")
        self.setup_slack_models(
            [self.candidate("A", "pa", "m-a", "KEY_A"),
             self.candidate("B", "pb", "m-b", "KEY_B")],
            {"pa": {"base_url": quota.base_url}, "pb": {"base_url": ok.base_url}})
        self.send("[ECHO] 第一轮事实：朱雀-3", "Ev1", ts="100.001")
        self.tick()
        self.deliver_all()
        self.assertEqual(self.state.status(1)["status"], "succeeded")
        # Allow A to be tried again for the second task.
        with self.state.write_transaction():
            self.state.policy.clear_cooldown("pa:KEY_A")
        self.send("[ECHO] 追问它的编号", "Ev2", ts="100.002")
        self.tick()
        row = self.state.status(2)
        self.assertEqual(row["status"], "succeeded")
        self.assertEqual([a["alias"] for a in row["attempts"]], ["A", "B"])
        prompt_a = quota.requests[-1]["prompt"]
        prompt_b = ok.requests[-1]["prompt"]
        self.assertEqual(prompt_a, prompt_b)
        self.assertIn("第一轮事实：朱雀-3", prompt_b)
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM call_attempts WHERE task_id=2").fetchone()[0], 2)


WEB_MCP = r'''#!{python}
import json, pathlib, sys
args = sys.argv[1:]
if "--version" in args:
    print("Playwright MCP 0.0.88"); sys.exit(0)
if "--help" in args:
    print("--headless --isolated --timeout-navigation --idle-timeout --no-webmcp "
          "--block-service-workers --output-dir --allowed-origins"); sys.exit(0)
log_path = pathlib.Path({log!r})
import os
with log_path.open("a") as _handle:
    _handle.write(json.dumps({{"tool": "start", "pid": os.getpid()}}) + "\n")
state = {{"url": None, "beta_sorted": False, "beta_page2": False, "typed": None, "popup": False}}

def log(entry):
    with log_path.open("a") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")

def body_for(url):
    if "search.example" in url:
        return ("- paragraph: 搜索结果页\n"
                '- link "Alpha latest" [ref=e1] [cursor=pointer]:\n  - /url: https://alpha.example/news\n'
                '- link "Beta list" [ref=e2] [cursor=pointer]:\n  - /url: https://beta.example/list\n'
                '- link "Gamma login" [ref=e3] [cursor=pointer]:\n  - /url: https://gamma.example/login\n'
                '- link "Private redirect" [ref=e4] [cursor=pointer]:\n  - /url: https://redirect.example/redirect-private\n')
    if "alpha.example" in url:
        return ('- paragraph: Alpha dynamic fact: 座位 37，更新于 2026-03-14\n'
                '- link "Alpha detail" [ref=e10] [cursor=pointer]:\n  - /url: https://alpha.example/detail\n')
    if "beta.example/list" in url:
        if state["beta_page2"]:
            return ('- paragraph: Beta list page 2 filtered: 最新 B-103 日期 2026-03-15\n'
                    '- link "Beta item B-103" [ref=e12] [cursor=pointer]:\n  - /url: https://beta.example/item/b103\n'
                    '- button "按时间排序" [ref=e5]\n- button "筛选最新" [ref=e4]\n'
                    '- button "下一页" [ref=e6]\n- button "删除全部" [ref=e8]\n'
                    '- button "打开新窗口" [ref=e11]\n'
                    '- textbox "站内搜索" [ref=e9]\n')
        return ('- paragraph: Beta list page 1: item B-101 日期 2026-03-10\n'
                '- link "Beta item B-101" [ref=e7] [cursor=pointer]:\n  - /url: https://beta.example/item/b101\n'
                '- button "按时间排序" [ref=e5]\n- button "筛选最新" [ref=e4]\n'
                '- button "下一页" [ref=e6]\n- button "删除全部" [ref=e8]\n'
                '- button "打开新窗口" [ref=e11]\n'
                '- textbox "站内搜索" [ref=e9]\n')
    if "beta.example/item/b103" in url:
        return '- paragraph: Beta detail fact: B-103 更新时间 2026-03-15\n'
    if "gamma.example/login" in url:
        return '- paragraph: Please sign in to continue\n'
    return '- paragraph: unknown page'

def page_text(url, title="Test Page", http=200):
    return (f"### Page\n- Page URL: {{url}}\n- Page Title: {{title}}\n- HTTP status: {{http}}\n"
            f"### Snapshot r1\n```yaml\n{{body_for(url)}}\n```")

def respond(i, result):
    print(json.dumps({{"jsonrpc": "2.0", "id": i, "result": result}}), flush=True)

def page_result(url):
    if "redirect-private" in url:
        return {{"content": [{{"type": "text", "text": page_text("https://localhost/secret", "Secret")}}], "isError": False}}
    return {{"content": [{{"type": "text", "text": page_text(url)}}], "isError": False}}

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    params = msg.get("params") or {{}}
    if method == "initialize":
        respond(msg["id"], {{"protocolVersion": "2025-06-18", "capabilities": {{"tools": {{}}}}}})
    elif method == "tools/list":
        respond(msg["id"], {{"tools": [{{"name": n}} for n in ("browser_navigate", "browser_snapshot", "browser_click", "browser_type", "browser_press_key", "browser_tabs")]}})
    elif method == "tools/call":
        name = params.get("name"); a = params.get("arguments") or {{}}
        if name == "browser_navigate":
            url = a.get("url"); state["url"] = url; log({{"tool": "navigate", "url": url}})
            respond(msg["id"], page_result(url))
        elif name == "browser_snapshot":
            url = state["url"] or "https://search.example/"
            respond(msg["id"], page_result(url))
        elif name == "browser_click":
            ref = a.get("target"); log({{"tool": "click", "ref": ref, "url": state["url"]}})
            if ref == "e4":
                state["beta_sorted"] = True
            if ref == "e6":
                state["beta_page2"] = True
            if ref == "e8":
                log({{"tool": "write", "ref": ref}})
            if ref == "e11":
                state["popup"] = True
            respond(msg["id"], {{"content": [{{"type": "text", "text": "clicked"}}], "isError": False}})
        elif name == "browser_type":
            log({{"tool": "type", "ref": a.get("target"), "text": a.get("text")}})
            state["typed"] = a.get("text")
            respond(msg["id"], {{"content": [{{"type": "text", "text": "typed"}}], "isError": False}})
        elif name == "browser_press_key":
            log({{"tool": "key", "key": a.get("key")}})
            respond(msg["id"], {{"content": [{{"type": "text", "text": "pressed"}}], "isError": False}})
        elif name == "browser_tabs":
            if a.get("action") == "list":
                text = "- [0] https://alpha.example/news (current)\n"
                if state["popup"]:
                    text += "- [1] https://localhost/secret-popup\n"
            else:
                text = "selected"
            respond(msg["id"], {{"content": [{{"type": "text", "text": text}}], "isError": False}})
        else:
            respond(msg["id"], {{"content": [{{"type": "text", "text": "unknown"}}], "isError": True}})
'''

WEB_CODEX = r'''#!{python}
import json, os, pathlib, subprocess, sys, tomllib, urllib.request, urllib.error
args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.999.0"); sys.exit(0)
if args == ["exec", "--help"]:
    print("--ephemeral --sandbox --skip-git-repo-check --output-last-message --config"); sys.exit(0)
overrides = [args[i + 1] for i, arg in enumerate(args) if arg == "-c"]
parsed = tomllib.loads("\n".join(overrides)) if overrides else {{}}
prompt = sys.stdin.read()
mode_path = pathlib.Path({capture!r}).with_suffix(".mode")
mode = mode_path.read_text() if mode_path.exists() else "compare"
server = parsed.get("mcp_servers", {{}}).get("vardnox_browser")
if args[:3] == ["mcp", "list", "--json"]:
    print(json.dumps([dict(name="vardnox_browser", enabled=True, transport=dict(
        type="stdio", command=server["command"], args=server["args"], env=None, env_vars=[], cwd=None))]))
    sys.exit(0)
capture = pathlib.Path({capture!r})
record = {{"prompt": prompt, "mode": mode, "tools": [], "events": []}}
reply = "普通聊天回复"

def call(proc, i, method, params):
    proc.stdin.write(json.dumps({{"jsonrpc": "2.0", "id": i, "method": method, "params": params}}) + "\n")
    proc.stdin.flush()
    return json.loads(proc.stdout.readline())

def tool(proc, i, name, arguments):
    result = call(proc, i, "tools/call", {{"name": name, "arguments": arguments}})["result"]
    text = "\n".join(item.get("text", "") for item in result.get("content", []))
    if result.get("isError"):
        return {{"ok": False, "error": text}}
    try:
        return json.loads(text)
    except ValueError:
        return {{"ok": True, "text": text}}

if server and mode != "plain":
    proc = subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    call(proc, 1, "initialize", {{"protocolVersion": "2025-06-18", "capabilities": {{}}, "clientInfo": {{"name": "codex", "version": "1"}}}})
    record["tools"] = [t["name"] for t in call(proc, 2, "tools/list", {{}})["result"]["tools"]]
    counter = [10]
    def t(name, arguments):
        counter[0] += 1
        out = tool(proc, counter[0], name, arguments)
        record["events"].append([name, arguments, out.get("ok"), out.get("error")])
        return out
    search = t("search_web", {{"query": "alpha beta latest"}})
    results = search.get("results", []) if search.get("ok") else []
    def find_result(key):
        for item in results:
            if key in item.get("url", ""):
                return item
        return None
    alpha_item = find_result("alpha.example")
    beta_item = find_result("beta.example")
    gamma_item = find_result("gamma.example")
    alpha = beta = None
    if mode == "compare":
        alpha = t("open_page", {{"url": alpha_item["url"]}}) if alpha_item else None
        beta = t("open_page", {{"url": beta_item["url"]}}) if beta_item else None
        reply = "比较结果："
        if alpha and alpha.get("ok"):
            reply += " Alpha: " + alpha.get("content", "")[:120]
        if beta and beta.get("ok"):
            reply += " Beta: " + beta.get("content", "")[:120]
    elif mode in ("interact", "fallback"):
        beta = t("open_page", {{"url": beta_item["url"]}}) if beta_item else None
        if beta and beta.get("ok"):
            controls = {{c["label"]: c["ref"] for c in beta.get("controls", [])}}
            t("web_action", {{"action": "filter", "ref": controls.get("筛选最新", "")}})
            t("web_action", {{"action": "next_page", "ref": controls.get("下一页", "")}})
            links = {{l["title"]: l["ref"] for l in beta.get("links", [])}}
            # The snapshot after actions is returned by web_action; find the B-103 link there.
            page2 = t("web_action", {{"action": "sort", "ref": controls.get("按时间排序", "")}})
            links = {{l["title"]: l["ref"] for l in page2.get("links", [])}} if page2.get("ok") else {{}}
            if "Beta item B-103" in links:
                t("open_page", {{"ref": links["Beta item B-103"]}})
        alpha = t("open_page", {{"url": alpha_item["url"]}}) if alpha_item else None
        reply = "交互比较结果：B-103 更新时间 2026-03-15；Alpha 更新于 2026-03-14。"
    elif mode == "limit":
        alpha = t("open_page", {{"url": alpha_item["url"]}}) if alpha_item else None
        beta = t("open_page", {{"url": beta_item["url"]}}) if beta_item else None
        reply = "部分结果：" + (alpha.get("content", "")[:120] if alpha and alpha.get("ok") else "无")
    elif mode == "write":
        beta = t("open_page", {{"url": beta_item["url"]}}) if beta_item else None
        if beta and beta.get("ok"):
            controls = {{c["label"]: c["ref"] for c in beta.get("controls", [])}}
            blocked = t("web_action", {{"action": "click", "ref": controls.get("删除全部", "")}})
            record["blocked"] = blocked
        alpha = t("open_page", {{"url": alpha_item["url"]}}) if alpha_item else None
        reply = "写操作被拒绝，读取 Alpha 成功。"
    elif mode == "login":
        login = t("open_page", {{"url": gamma_item["url"]}}) if gamma_item else None
        record["login"] = login
        alpha = t("open_page", {{"url": alpha_item["url"]}}) if alpha_item else None
        reply = "登录墙已停止，改用公开来源。"
    elif mode == "redirect":
        redirect = None
        for item in results:
            if "redirect-private" in item.get("url", ""):
                redirect = t("open_page", {{"url": item["url"]}})
        record["redirect"] = redirect
        alpha = t("open_page", {{"url": alpha_item["url"]}}) if alpha_item else None
        reply = "跨域私有跳转被拒绝，读取 Alpha 成功。"
    elif mode == "plain":
        reply = "普通聊天回复"
    proc.stdin.close(); proc.wait(timeout=5)

provider = parsed.get("model_provider")
if provider:
    cfg = parsed["model_providers"][provider]
    env_key = cfg.get("env_key")
    credential = os.environ.get(env_key, "") if env_key else ""
    body = json.dumps({{"model": parsed.get("model"), "prompt": prompt,
                       "credential_name": env_key, "tools": record["tools"]}}).encode()
    request = urllib.request.Request(cfg["base_url"].rstrip("/") + "/respond", data=body,
                                     headers={{"Content-Type": "application/json",
                                               "Authorization": "Bearer " + credential}})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            payload = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        retry = exc.headers.get("Retry-After")
        capture.write_text(json.dumps(record, ensure_ascii=False))
        if exc.code == 429:
            print(f"error: rate_limit_exceeded (status 429) retry after {{retry or 60}}", file=sys.stderr)
        elif exc.code in (402, 403):
            print("error: insufficient_quota quota exceeded", file=sys.stderr)
        else:
            print("error: provider request failed", file=sys.stderr)
        sys.exit(1)
    record["endpoint_reply"] = payload.get("reply")
    reply = reply if mode != "plain" else payload.get("reply", reply)
capture.write_text(json.dumps(record, ensure_ascii=False))
out = args[args.index("--output-last-message") + 1]
pathlib.Path(out).write_text(reply, encoding="utf-8")
'''


class PublicWebTests(SlackModelsBase):
    def setUp(self):
        super().setUp()
        self.mcp = self.root / "web-mcp"
        self.mcp_log = self.root / "web-mcp.log"
        self.mcp.write_text(WEB_MCP.format(python=sys.executable, log=str(self.mcp_log)))
        self.mcp.chmod(0o700)
        self.web_codex = self.root / "web-codex"
        self.web_capture = self.root / "web-capture.json"
        self.web_codex.write_text(WEB_CODEX.format(python=sys.executable, capture=str(self.web_capture)))
        self.web_codex.chmod(0o700)
        self.endpoint_a = self.make_endpoint("ok")
        self.endpoint_b = self.make_endpoint("ok")
        self.env(KEY_A="ka", KEY_B="kb")
        self.patch_resolver = patch("vardnox.core.web_reader._resolve_public", return_value=None)
        self.patch_resolver.start()
        self.addCleanup(self.patch_resolver.stop)
        for name in ("_SETTLE_POLL_SECONDS", "_SETTLE_NAV_MIN_SECONDS", "_SETTLE_ACTION_MIN_SECONDS"):
            self.enterContext(patch(f"vardnox.core.web_reader.{name}", 0.0))
        self.write_web_config()

    def write_web_config(self, *, max_pages=10, max_sites=6, max_actions=20,
                         browser_enabled="true", extra_browser=""):
        self.write_models_config(
            [self.candidate("A", "pa", "model-a", "KEY_A"),
             self.candidate("B", "pb", "model-b", "KEY_B")],
            {"pa": {"base_url": self.endpoint_a.base_url}, "pb": {"base_url": self.endpoint_b.base_url}},
            extra=SLACK_CFG)
        # Replace harness with the web-capable fake Codex and add public_web browser config.
        text = self.config_path.read_text().replace(json.dumps(str(self.codex)), json.dumps(str(self.web_codex)))
        text += f"""
[browser]
enabled = {browser_enabled}
mode = "public_web"
command = {json.dumps(str(self.mcp))}
navigation_timeout_seconds = 10
idle_timeout_seconds = 60
search_url = "https://search.example/find?q={{query}}"
max_sites = {max_sites}
max_pages = {max_pages}
max_actions = {max_actions}
{extra_browser}
"""
        self.config_path.write_text(text)
        if getattr(self, "state", None) is not None:
            try:
                self.state.db.close()
            except Exception:
                pass
        self.state = State(self.home)
        self.addCleanup(self.state.db.close)
        slack._prepare(self.state)
        self.bridge = slack.Bridge(self.home, slack.load_slack_config(
            tomllib.loads(self.config_path.read_text())), "B1")
        self.socket = Mock()
        self.web = Mock()
        self.web.chat_postMessage.return_value = {"ts": "200.100"}

    def run_web(self, mode, text="比较 alpha 和 beta 的最新动态"):
        self._web_counter = getattr(self, "_web_counter", 0) + 1
        self.web_capture.with_suffix(".mode").write_text(mode)
        self.send(text, f"EvWeb{self._web_counter}", ts=f"100.{self._web_counter:03d}")
        self.tick()

    def mcp_events(self):
        if not self.mcp_log.exists():
            return []
        return [json.loads(line) for line in self.mcp_log.read_text().splitlines() if line.strip()]

    def test_no_url_comparison_reads_two_sites_and_cites_sources(self):
        self.run_web("compare")
        row = self.state.status(1)
        self.assertEqual(row["status"], "succeeded", row)
        self.assertIn("Alpha", row["result"])
        self.assertIn("Beta", row["result"])
        sources = json.loads(row["browser"]["sources"])
        urls = {item["url"] for item in sources}
        self.assertIn("https://alpha.example/news", urls)
        self.assertIn("https://beta.example/list", urls)
        capture = json.loads(self.web_capture.read_text())
        self.assertEqual(capture["tools"], ["search_web", "open_page", "web_action"])
        self.assertEqual(self.state.db.execute("SELECT used FROM policy_days").fetchone()[0], 1)
        self.bridge.deliver_one(self.state, self.web)
        self.bridge.deliver_one(self.state, self.web)
        reply = self.web.chat_postMessage.call_args.kwargs["text"]
        self.assertIn("来源 1：https://", reply)
        self.assertIn("来源 2：https://", reply)
        self.assertIn("读取于", reply)

    def test_interaction_filter_paginate_open_detail_and_cross_site(self):
        self.run_web("interact")
        row = self.state.status(1)
        self.assertEqual(row["status"], "succeeded", row)
        self.assertIn("B-103 更新时间 2026-03-15", row["result"])
        self.assertIn("Alpha 更新于 2026-03-14", row["result"])
        events = self.mcp_events()
        clicks = [e["ref"] for e in events if e["tool"] == "click"]
        self.assertIn("e4", clicks)  # filter
        self.assertIn("e6", clicks)  # paginate
        navigations = [e["url"] for e in events if e["tool"] == "navigate"]
        self.assertIn("https://beta.example/item/b103", navigations)
        self.assertIn("https://alpha.example/news", navigations)
        self.assertFalse(any(e["tool"] in ("type", "write") for e in events))
        sources = {item["url"] for item in json.loads(row["browser"]["sources"])}
        self.assertIn("https://beta.example/item/b103", sources)

    def test_login_wall_write_click_and_private_redirect_are_blocked(self):
        # Login wall stops that path; a public source still succeeds.
        self.run_web("login")
        row = self.state.status(1)
        self.assertEqual(row["status"], "succeeded", row)
        capture = json.loads(self.web_capture.read_text())
        self.assertFalse(capture["login"]["ok"])
        self.assertIn("login_required", capture["login"]["error"])
        self.assertFalse(any(e["tool"] in ("type", "key", "write") for e in self.mcp_events()))
        # Write-labelled button never reaches the browser.
        self.write_web_config()
        self.run_web("write")
        row = self.state.status(2)
        self.assertEqual(row["status"], "succeeded", row)
        self.assertFalse(json.loads(self.web_capture.read_text())["blocked"]["ok"])
        self.assertNotIn("e8", [e.get("ref") for e in self.mcp_events() if e["tool"] == "click"])
        # Private redirect is rejected and not counted as a source.
        self.write_web_config()
        self.run_web("redirect")
        row = self.state.status(3)
        self.assertEqual(row["status"], "succeeded", row)
        capture = json.loads(self.web_capture.read_text())
        self.assertFalse(capture["redirect"]["ok"])
        urls = {item["url"] for item in json.loads(row["browser"]["sources"])}
        self.assertNotIn("https://localhost/secret", urls)
        self.assertIn("https://alpha.example/news", urls)

    def test_limits_give_partial_verified_result(self):
        self.write_web_config(max_pages=2)
        self.run_web("limit")
        row = self.state.status(1)
        self.assertEqual(row["status"], "succeeded", row)
        self.assertIn("部分结果", row["result"])
        sources = json.loads(row["browser"]["sources"])
        self.assertEqual([item["url"] for item in sources], ["https://alpha.example/news"])
        capture = json.loads(self.web_capture.read_text())
        errors = [event[3] for event in capture["events"] if not event[2]]
        self.assertTrue(any("limit_reached" in (error or "") for error in errors))

    def test_midway_429_switch_preserves_progress_without_duplicate_actions(self):
        self.endpoint_a.behaviour = "rate"
        self.run_web("fallback")
        row = self.state.status(1)
        self.assertEqual(row["status"], "succeeded", row)
        self.assertEqual([(a["alias"], a["outcome"]) for a in row["attempts"]],
                         [("A", "failed"), ("B", "succeeded")])
        self.assertIn("B-103 更新时间 2026-03-15", row["result"])
        events = self.mcp_events()
        clicks = [e["ref"] for e in events if e["tool"] == "click"]
        self.assertEqual(sorted(clicks), ["e4", "e5", "e6"])
        self.assertEqual(len(clicks), len(set(clicks)))  # no duplicate action after switch
        self.assertEqual(len([e for e in events if e["tool"] == "navigate"]), 4)
        sources = {item["url"] for item in json.loads(row["browser"]["sources"])}
        self.assertIn("https://alpha.example/news", sources)
        self.assertIn("https://beta.example/item/b103", sources)
        prompts = [request["prompt"] for request in self.endpoint_a.requests + self.endpoint_b.requests]
        self.assertEqual(len(prompts), 2)
        self.assertEqual(prompts[0], prompts[1])
        self.assertIn("Public web limits", prompts[0])
        self.assertNotIn("## Identity", prompts[0])

    def test_ordinary_chat_bare_link_and_invalid_config_do_not_grant_web(self):
        self.run_web("plain", "你好")
        self.assertEqual(self.state.status(1)["status"], "succeeded")
        self.assertIsNone(self.state.status(1)["browser"])
        self.run_web("plain", "https://alpha.example/news")
        self.assertEqual(self.state.status(2)["status"], "succeeded")
        self.assertIsNone(self.state.status(2)["browser"])
        self.assertFalse(self.mcp_log.exists())
        # Broken [browser] config must cancel an explicit web request without charge.
        self.write_web_config(browser_enabled='"true"')
        self.send("比较 alpha 和 beta 的最新动态", "EvWebInvalid", ts="100.099")
        row = self.state.status(3)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["task"], "[浏览请求未执行：browser_unavailable]")
        self.assertEqual(row["attempts"], [])
        self.assertFalse(self.mcp_log.exists())

    def test_action_budget_and_session_close_kill_browser_process(self):
        from vardnox.core.browser import load_browser_config
        from vardnox.core.web_reader import WebSession
        self.write_web_config(max_actions=1)
        cfg = load_browser_config(tomllib.loads(self.config_path.read_text()))
        session = WebSession({"query": "x", "seed_url": None}, cfg, 10)
        try:
            search = session.dispatch({"op": "search_web", "arguments": {"query": "alpha beta"}})
            self.assertTrue(search["ok"], search)
            beta = [r for r in search["results"] if "beta.example" in r["url"]][0]
            opened = session.dispatch({"op": "open_page", "arguments": {"url": beta["url"]}})
            self.assertTrue(opened["ok"], opened)
            controls = {c["label"]: c["ref"] for c in opened["controls"]}
            first = session.dispatch({"op": "web_action", "arguments": {
                "action": "filter", "ref": controls["筛选最新"]}})
            self.assertTrue(first["ok"], first)
            second = session.dispatch({"op": "web_action", "arguments": {
                "action": "next_page", "ref": controls["下一页"]}})
            self.assertFalse(second["ok"])
            self.assertEqual(second["error"], "limit_reached")
        finally:
            session.close()
        starts = [e["pid"] for e in self.mcp_events() if e["tool"] == "start"]
        self.assertEqual(len(starts), 1)
        with self.assertRaises(ProcessLookupError):
            os.kill(starts[0], 0)

    def test_new_window_pointing_to_private_target_is_rejected(self):
        from vardnox.core.browser import load_browser_config
        from vardnox.core.web_reader import WebSession
        self.write_web_config()
        cfg = load_browser_config(tomllib.loads(self.config_path.read_text()))
        session = WebSession({"query": "x", "seed_url": None}, cfg, 10)
        try:
            search = session.dispatch({"op": "search_web", "arguments": {"query": "alpha beta"}})
            beta = [r for r in search["results"] if "beta.example" in r["url"]][0]
            opened = session.dispatch({"op": "open_page", "arguments": {"url": beta["url"]}})
            controls = {c["label"]: c["ref"] for c in opened["controls"]}
            result = session.dispatch({"op": "web_action", "arguments": {
                "action": "click", "ref": controls["打开新窗口"]}})
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"], "unsupported_redirect")
        finally:
            session.close()

    def test_public_url_policy_rejects_private_and_local_targets(self):
        from vardnox.core.web_reader import validate_public_url
        for bad in ("http://alpha.example/", "https://localhost/", "https://127.0.0.1/",
                    "https://169.254.169.254/latest/meta-data", "https://user:pass@alpha.example/",
                    "https://alpha.example:8443/", "https://metadata.google.internal/",
                    "file:///etc/passwd", "https://alpha.example/a b"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_public_url(bad)
        self.assertEqual(validate_public_url("https://Alpha.Example:443/x?q=1#frag"),
                         "https://alpha.example/x?q=1")
        def deny(host):
            if host.endswith("private.example"):
                raise ValueError("non-public")
        with patch("vardnox.core.web_reader._resolve_public", side_effect=deny):
            with self.assertRaises(ValueError):
                validate_public_url("https://internal.private.example/")
