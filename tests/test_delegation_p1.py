"""P1 acceptance: capability executor, planning, budgets, recovery, saved plans and rules."""
import io
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vardnox import slack
from vardnox.core import delegation, service_state
from vardnox.core.errors import TaskFailure
from vardnox.core.gateway import cli
from vardnox.core.governance import read_config
from vardnox.core.scheduler import work
from vardnox.core.state import State
from vardnox.home import initialize


SCHEDULE_PLAN = {
    "revision": 1,
    "steps": [
        {"id": "a", "cap": "file.read@1", "input": "ref:first"},
        {"id": "b", "cap": "file.read@1", "input": "ref:second"},
        {"id": "c", "cap": "schedule.parse@1", "text": "step:a", "source": "first"},
        {"id": "d", "cap": "schedule.parse@1", "text": "step:b", "source": "second"},
        {"id": "e", "cap": "time.normalize@1", "inputs": ["step:c", "step:d"],
         "zone": "Asia/Shanghai"},
        {"id": "f", "cap": "interval.intersect@1", "inputs": ["step:e"]},
        {"id": "g", "cap": "report.render@1", "conflicts": "step:f", "title": "日程冲突",
         "include_source": True},
    ],
    "checks": ["both_inputs_covered", "source_reference_per_item"],
}


def completed(text, response_id="resp_1", wire="responses"):
    if wire == "responses":
        return {"id": response_id, "status": "completed",
                "output": [{"type": "message", "role": "assistant",
                            "content": [{"type": "output_text", "text": text}]}],
                "usage": {"total_tokens": 10}}
    return {"id": response_id, "choices": [{"index": 0, "finish_reason": "stop",
                                            "message": {"role": "assistant", "content": text}}],
            "usage": {"total_tokens": 10}}


class ModelServer:
    def __init__(self):
        self.requests = []
        self.queue = []
        self.default = None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw.decode("utf-8"))
                except ValueError:
                    body = {"_raw": raw.decode("utf-8", "replace")}
                owner.requests.append({"path": self.path, "body": body,
                                       "headers": dict(self.headers)})
                spec = owner.queue.pop(0) if owner.queue else owner.default
                if callable(spec):
                    spec = spec(body, self.path)
                if spec is None:
                    spec = completed("OK", wire=("chat" if "chat" in self.path else "responses"))
                if isinstance(spec, tuple) and spec[0] == "status":
                    status, headers, payload = spec[1], spec[2], spec[3]
                    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", headers.get("Content-Type", "application/json"))
                    for key, value in headers.items():
                        if key.lower() != "content-type":
                            self.send_header(key, value)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if isinstance(spec, tuple) and spec[0] == "sse":
                    data = spec[1].encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                data = json.dumps(spec, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def push(self, spec):
        self.queue.append(spec)

    def plan(self, plan):
        self.push(completed(json.dumps(plan, ensure_ascii=False)))

    def text(self, text):
        self.push(completed(text))

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class P1Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.home = base / "home"
        self.root = base / "inputs"
        self.root.mkdir()
        initialize(self.home)
        self.server = ModelServer()
        self.addCleanup(self.server.close)
        self.clock = self.enterContext(patch("time.time", return_value=1800000000.0))
        self.env = self.enterContext(patch.dict(os.environ, {"KEY_A": "synthetic-secret-a"}))
        self.harness = Mock()
        self.harness.check.return_value = "offline"
        self.harness.run.side_effect = AssertionError("native harness must not be called")
        self.write_config()
        self.state = State(self.home)
        self.addCleanup(lambda: self.state.db.close())
        slack._prepare(self.state)
        self.posts = []
        self.socket = Mock()
        self.web = Mock()
        self.web.chat_postMessage.return_value = {"ok": True, "ts": "200.000001",
                                                  "channel": "D1"}
        self.bridge = slack.Bridge(
            self.home, slack.load_slack_config(read_config(self.home)), "B1", bot_user_id="UBOT")
        self.events = 0

    def chat_postMessage(self, **message):
        self.posts.append(message)
        return {"ok": True, "ts": f"200.{len(self.posts):06}",
                "channel": "D9" if message["channel"].startswith("U") else message["channel"]}

    def config_text(self, **overrides):
        delegation_section = overrides.pop("delegation", None) or (
            'enabled = true\nallowed_roots = [%s]\nmax_steps = 8\nmax_revisions = 3\n'
            'max_model_calls = 5\nmax_requests = 50\nmax_bytes = 1000000\nmax_items = 200\n'
            'max_amount = 0\ntotal_timeout_seconds = 300\nretry_delays = [30, 60]'
            % json.dumps(str(self.root)))
        candidate = overrides.pop("candidate", None) or (
            'alias = "A"\nprovider = "p"\nmodel = "m"\ncredential = "KEY_A"\n'
            'permission = "auto"\npricing = "free"')
        wire = overrides.pop("wire", "responses")
        return f'''execution_enabled = true
timeout_seconds = 120
[slack]
enabled = true
app_id = "A1"
team_id = "T1"
user_id = "U1"
channel_ids = ["C1"]
channel_results = true
[policy]
failure_threshold = 3
daily_call_limit = 100
[delegation]
{delegation_section}
[[models.candidates]]
{candidate}
[providers.p]
base_url = "http://127.0.0.1:{self.server.port}/v1"
wire_api = "{wire}"
[quotas."p:KEY_A"]
max_requests = 200
'''

    def write_config(self, **overrides):
        (self.home / "config.toml").write_text(self.config_text(**overrides), encoding="utf-8")

    def write_input(self, name, content):
        path = self.root / name
        path.write_text(content, encoding="utf-8")
        return str(path)

    def call(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            cli(lambda config: self.harness, ["--home", str(self.home), *args])
        return out.getvalue()

    def delegate(self, goal, *extra):
        return json.loads(self.call("delegate", goal, *extra))

    def tick(self):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            work(self.home, self.state, lambda config: self.harness, once=True)

    def deliver(self, count=12):
        for _ in range(count):
            self.bridge.deliver_one(self.state, self)

    def send(self, text, *, channel="D1", thread=None, event_id=None, **fields):
        self.events += 1
        self.clock.return_value += 0.01
        dm = channel.startswith("D")
        event = dict(type="message" if dm else "app_mention", channel=channel,
                     channel_type="im" if dm else "channel", user="U1",
                     ts=f"100.{self.events:06}", text=text)
        if thread:
            event["thread_ts"] = thread
        event.update(fields)
        payload = dict(type="event_callback", team_id="T1", api_app_id="A1",
                       event_id=event_id or f"Ev{self.events}", event=event)
        request = SimpleNamespace(type="events_api", envelope_id=f"e{self.events}",
                                  payload=payload)
        self.bridge.receive(self.socket, request)
        return event["ts"]

    def run_show(self, run_id):
        return json.loads(self.call("run", "show", str(run_id)))

    def task_status(self, task_id):
        return self.state.status(task_id)


class DelegationStatusTests(P1Base):
    def test_owner_queries_queued_and_unconfirmed_terminal_without_execution(self):
        first = self.write_input("first.txt", "2026-01-05 01:00-02:00 UTC 活动甲\n")
        second = self.write_input("second.txt", "2026-01-05 09:30-10:30 Asia/Shanghai 活动乙\n")
        self.server.plan(SCHEDULE_PLAN)
        thread = self.send(f"比较两份活动日程\n输入 first={first}\n输入 second={second}")
        self.assertEqual(self.state.db.execute(
            "SELECT kind FROM slack_messages WHERE task_id=1").fetchone()[0], "delegation")
        self.send("状态 #1", thread=thread)
        self.deliver()
        self.assertIn("任务 #1 · 等待执行", self.state.db.execute(
            "SELECT response FROM slack_queries ORDER BY id DESC LIMIT 1").fetchone()[0])
        self.assertEqual(self.server.requests, [])
        self.tick()
        self.assertEqual(self.task_status(1)["status"], "succeeded")
        with patch.object(self, "chat_postMessage", side_effect=TimeoutError("uncertain")):
            self.deliver()
        self.assertEqual(self.state.db.execute(
            "SELECT state FROM deliveries WHERE task_id=1 AND category='terminal'"
        ).fetchone()[0], "unconfirmed")
        # Restart the actual bridge before checking the persisted terminal.
        self.state.db.close()
        self.state = State(self.home)
        slack._prepare(self.state)
        self.bridge = slack.Bridge(self.home, slack.load_slack_config(read_config(self.home)),
                                   "B1", bot_user_id="UBOT")
        before = len(self.server.requests)
        budget = self.state.db.execute("SELECT * FROM policy_days").fetchall()
        self.send("状态 #1", thread=thread)
        self.deliver()
        replies = [p["text"] for p in self.posts if p["text"].startswith("任务 #1 · 成功")]
        self.assertEqual(len(replies), 1)
        self.assertIn("终态未确认", replies[0])
        self.assertEqual(len(self.server.requests), before)
        self.assertEqual(self.state.db.execute("SELECT * FROM policy_days").fetchall(), budget)
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 1)

    def test_delegation_status_respects_dm_and_binding_boundaries(self):
        self.send("读取公开页面并总结")
        self.send("状态 #1", channel="D2")
        self.deliver()
        self.assertEqual(self.state.db.execute(
            "SELECT response FROM slack_queries ORDER BY id DESC LIMIT 1").fetchone()[0],
            "该任务号不可查询。")
        previous = len(self.posts)
        self.send("状态 #1", user="U2")
        self.send("<@UBOT> 状态 #1", channel="C1")
        self.deliver()
        self.assertEqual(len(self.posts), previous)
        # Simulate a stale route owned by another bot; it must remain hidden.
        self.state.db.execute("UPDATE slack_messages SET bot_id='OTHER' WHERE task_id=1")
        self.send("状态 #1")
        self.deliver()
        self.assertEqual(self.state.db.execute(
            "SELECT response FROM slack_queries ORDER BY id DESC LIMIT 1").fetchone()[0],
            "该任务号不可查询。")
        self.assertEqual(self.server.requests, [])
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 1)


class CapabilityExecutionTests(P1Base):
    def test_a01_new_goal_via_slack_conflict_and_variant(self):
        first = self.write_input("first.txt", "2026-01-05 01:00-02:00 UTC 活动甲\n")
        second = self.write_input("second.txt", "2026-01-05 09:30-10:30 Asia/Shanghai 活动乙\n")
        self.server.plan(SCHEDULE_PLAN)
        self.send(f"比较两份活动日程，按北京时间列出冲突场次，标出原始时间和出处\n"
                  f"输入 first={first}\n输入 second={second}")
        self.tick()
        run = self.run_show(1)
        self.assertEqual(run["run"]["status"], "succeeded", run)
        task = self.task_status(1)
        self.assertEqual(task["status"], "succeeded")
        self.assertIn("2026-01-05 09:30 – 2026-01-05 10:00", task["result"])
        self.assertIn("Asia/Shanghai", task["result"])
        self.assertIn("来源：first", task["result"])
        self.assertIn("来源：second", task["result"])
        self.assertEqual(len(self.server.requests), 1)
        sent = json.dumps(self.server.requests[0]["body"], ensure_ascii=False)
        self.assertIn("比较两份活动日程", sent)
        self.assertIn("first", sent)
        self.assertNotIn("活动甲", sent)  # file contents stay local
        self.assertNotIn("synthetic-secret-a", sent)
        # Variant: second starts at 10:00 -> no conflict, same plan code.
        second2 = self.write_input("second2.txt", "2026-01-05 10:00-11:00 Asia/Shanghai 活动乙\n")
        self.server.plan(SCHEDULE_PLAN)
        self.send(f"比较两份活动日程\n输入 first={first}\n输入 second={second2}")
        self.tick()
        task2 = self.task_status(2)
        self.assertEqual(task2["status"], "succeeded")
        self.assertIn("冲突数：0", task2["result"])
        self.assertEqual(len(self.server.requests), 2)

    def test_a01_different_domain_goal_without_new_task_code(self):
        path = self.write_input("items.json", json.dumps([
            {"url": "https://Example.com/a?utm_source=x", "title": "A", "source": "s1"},
            {"url": "https://example.com/a", "title": "A", "source": "s2"},
            {"url": "https://example.com/b", "title": "B", "source": "s1"},
        ]))
        plan = {"revision": 1, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:items"},
            {"id": "b", "cap": "json.parse@1", "text": "step:a"},
            {"id": "c", "cap": "data.dedupe@1", "items": "step:b"},
            {"id": "d", "cap": "report.render@1", "items": "step:c", "title": "去重"},
        ], "checks": ["both_inputs_covered"]}
        self.server.plan(plan)
        result = self.delegate("整理链接清单并去重", "--input", f"items={path}")
        self.tick()
        task = self.task_status(result["task_id"])
        self.assertEqual(task["status"], "succeeded", task)
        show = self.run_show(result["run_id"])
        final = show["result"]["final"]
        self.assertEqual(final["item_count"], 2)
        self.assertEqual(show["run"]["status"], "succeeded")
        self.assertEqual(len(self.server.requests), 1)

    def test_d01_invalid_plans_rejected_before_any_business_call(self):
        first = self.write_input("first.txt", "2026-01-05 01:00-02:00 UTC 甲\n")
        cases = [
            {"revision": 1, "steps": [{"id": "a", "cap": "shell.exec@1", "cmd": "id"}],
             "checks": []},
            {"revision": 1, "steps": [
                {"id": "a", "cap": "data.dedupe@1", "items": "step:b"},
                {"id": "b", "cap": "data.dedupe@1", "items": "step:a"}], "checks": []},
            {"revision": 1, "steps": [{"id": "a", "cap": "file.read@1", "input": "ref:first"}],
             "checks": [], "authorization": "admin"},
            {"revision": 1, "steps": [
                {"id": "a", "cap": "file.read@1", "input": "ref:first",
                 "command": "cat /etc/passwd"}], "checks": []},
            {"revision": 1, "steps": [
                {"id": "a", "cap": "file.read@1", "path": "/etc/passwd"}], "checks": []},
            {"revision": 1, "steps": [
                {"id": "a", "cap": "file.read@1", "input": "ref:missing"}], "checks": []},
            {"revision": 1, "steps": [
                {"id": "a", "cap": "file.read@1", "input": "ref:first"},
                {"id": "a", "cap": "file.read@1", "input": "ref:first"}], "checks": []},
            {"revision": 1, "steps": [], "checks": []},
        ]
        for index, plan in enumerate(cases, 1):
            with self.subTest(case=index):
                path = self.root.parent / f"plan{index}.json"
                path.write_text(json.dumps(plan), encoding="utf-8")
                result = self.delegate("检查非法方案", "--plan-file", str(path),
                                       "--input", f"first={first}")
                self.assertEqual(result["status"], "failed")
                show = self.run_show(result["run_id"])
                self.assertEqual(show["run"]["status"], "failed")
                self.assertEqual(show["steps"], [])
                self.assertEqual(self.server.requests, [])
                self.assertEqual(self.state.db.execute(
                    "SELECT count(*) FROM call_attempts").fetchone()[0], 0)

    def test_a06_permissions_roots_credentials_and_original_files(self):
        first = self.write_input("first.txt", "PRIVATE_MARKER 2026-01-05 01:00-02:00 UTC 甲\n")
        outside = self.root.parent / "outside.txt"
        outside.write_text("OUTSIDE_MARKER", encoding="utf-8")
        # Out-of-root explicit path rejected statically.
        plan = {"revision": 1, "steps": [
            {"id": "a", "cap": "file.read@1", "path": str(outside)}], "checks": []}
        path = self.root.parent / "outside-plan.json"
        path.write_text(json.dumps(plan), encoding="utf-8")
        result = self.delegate("读外部文件", "--plan-file", str(path))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.run_show(result["run_id"])["run"]["error_code"], "path_not_allowed")
        self.assertEqual(self.server.requests, [])
        # Traversal and symlink attempts fail at execution.
        for index, target in enumerate(("../outside.txt", "link.txt"), 1):
            if target == "link.txt":
                os.symlink(outside, self.root / "link.txt")
            plan = {"revision": 1, "steps": [
                {"id": "a", "cap": "file.read@1", "path": target}], "checks": []}
            path = self.root.parent / f"traverse{index}.json"
            path.write_text(json.dumps(plan), encoding="utf-8")
            result = self.delegate("读穿越路径", "--plan-file", str(path))
            self.tick()
            task = self.task_status(result["task_id"])
            self.assertEqual(task["status"], "failed")
            self.assertEqual(task["error_code"], "path_not_allowed")
            self.assertNotIn("OUTSIDE_MARKER", str(task["result"]))
        # Report writes only into the run output directory; original unchanged.
        plan = {"revision": 1, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:first"},
            {"id": "b", "cap": "report.render@1", "title": "摘要"},
        ], "checks": []}
        path = self.root.parent / "report-plan.json"
        path.write_text(json.dumps(plan), encoding="utf-8")
        before = Path(first).read_bytes()
        result = self.delegate("生成摘要", "--plan-file", str(path), "--input", f"first={first}")
        self.tick()
        show = self.run_show(result["run_id"])
        self.assertEqual(show["run"]["status"], "succeeded")
        report_path = Path(show["result"]["final"]["path"])
        self.assertTrue(report_path.exists())
        self.assertIn(str(self.home / "runtime/delegation"), str(report_path))
        self.assertEqual(Path(first).read_bytes(), before)
        # Credentials and private file content never enter the planner request.
        self.server.plan(SCHEDULE_PLAN)
        second = self.write_input("second.txt", "2026-01-05 09:30-10:30 Asia/Shanghai 乙\n")
        self.delegate("比较两份日程", "--input", f"first={first}", "--input", f"second={second}")
        self.tick()
        body = json.dumps(self.server.requests[-1]["body"], ensure_ascii=False)
        self.assertNotIn("PRIVATE_MARKER", body)
        self.assertNotIn("synthetic-secret-a", body)
        self.assertNotIn(str(self.root), body)

    def test_d06_deterministic_steps_run_without_harness_or_model(self):
        first = self.write_input("first.txt", "2026-01-05 01:00-02:00 UTC 甲\n")
        self.harness.check.side_effect = AssertionError("preflight must be skipped")
        plan = {"revision": 1, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:first"},
            {"id": "b", "cap": "report.render@1", "title": "报告"},
        ], "checks": ["both_inputs_covered"]}
        path = self.root.parent / "det.json"
        path.write_text(json.dumps(plan), encoding="utf-8")
        result = self.delegate("本地处理", "--plan-file", str(path), "--input", f"first={first}")
        self.tick()
        self.assertEqual(self.task_status(result["task_id"])["status"], "succeeded")
        self.assertEqual(self.server.requests, [])
        # Without any model route, a model step blocks while earlier steps stay.
        self.write_config(delegation=(
            f'enabled = true\nallowed_roots = [{json.dumps(str(self.root))}]\nmax_model_calls = 2'))
        del os.environ["KEY_A"]
        plan2 = {"revision": 1, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:first"},
            {"id": "b", "cap": "model.analyze@1", "prompt": "summarize"},
        ], "checks": []}
        path2 = self.root.parent / "det2.json"
        path2.write_text(json.dumps(plan2), encoding="utf-8")
        result2 = self.delegate("读取并分析", "--plan-file", str(path2),
                                "--input", f"first={first}")
        self.tick()
        task = self.task_status(result2["task_id"])
        self.assertEqual(task["status"], "succeeded")
        self.assertIn("部分成果", task["result"])
        show = self.run_show(result2["run_id"])
        self.assertEqual(show["run"]["status"], "partial")
        self.assertEqual(show["steps"][1]["error_code"], "no_model_route")
        self.assertEqual(self.server.requests, [])

    def test_d07_oversized_malformed_and_empty_outputs_are_not_success(self):
        big = self.write_input("big.txt", "x" * 5000)
        plan = {"revision": 1, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:big"}], "checks": []}
        path = self.root.parent / "big.json"
        path.write_text(json.dumps(plan), encoding="utf-8")
        result = self.delegate("读大文件", "--plan-file", str(path), "--input", f"big={big}",
                               "--max-bytes", "1000")
        self.tick()
        task = self.task_status(result["task_id"])
        self.assertEqual(task["status"], "failed")
        self.assertIn("budget_exhausted", task["result"])
        # Malformed schedule is an error, never "no change".
        bad = self.write_input("bad.txt", "not a schedule line\n")
        plan = {"revision": 1, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:bad"},
            {"id": "b", "cap": "schedule.parse@1", "text": "step:a"}], "checks": []}
        path = self.root.parent / "bad.json"
        path.write_text(json.dumps(plan), encoding="utf-8")
        result = self.delegate("解析坏日程", "--plan-file", str(path), "--input", f"bad={bad}")
        self.tick()
        show = self.run_show(result["run_id"])
        self.assertEqual(show["run"]["status"], "partial")
        self.assertEqual(show["steps"][1]["error_code"], "invalid_format")


class PlanningTests(P1Base):
    def test_a02_discussion_quote_negation_plan_only_and_missing_input(self):
        for text in ("能做吗？", "“比较两份日程”", "先不要执行"):
            self.send(text)
        self.deliver()
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM runs").fetchone()[0], 0)
        self.assertEqual(self.server.requests, [])
        self.assertEqual(self.state.db.execute(
            "SELECT count(*) FROM slack_queries").fetchone()[0], 3)
        # Plan-only: one budgeted planner call, zero business steps.
        first = self.write_input("first.txt", "2026-01-05 01:00-02:00 UTC 甲\n")
        second = self.write_input("second.txt", "2026-01-05 09:30-10:30 Asia/Shanghai 乙\n")
        self.server.plan(SCHEDULE_PLAN)
        self.send(f"仅给我方案：比较两份日程\n输入 first={first}\n输入 second={second}")
        self.tick()
        show = self.run_show(1)
        self.assertEqual(show["run"]["status"], "succeeded")
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual([s["attempts"] for s in show["steps"]], [0] * 7)
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM delegation_rules").fetchone()[0], 0)
        self.assertFalse((self.home / "runtime/delegation/1/report.md").exists())
        # Missing input keeps goal id and asks; supplement resumes once.
        self.send("比较两份日程")
        self.deliver()
        needs = self.state.db.execute("SELECT * FROM goals WHERE intent='needs_input'").fetchone()
        self.assertIsNotNone(needs)
        task_id = self.state.db.execute(
            "SELECT task_id FROM runs WHERE goal_id=?", (needs["id"],)).fetchone()[0]
        self.assertEqual(self.task_status(task_id)["status"], "needs_input")
        self.assertIn("缺少必要输入", str(self.posts_containing("缺少必要输入")))
        requests_before = len(self.server.requests)
        self.server.plan(SCHEDULE_PLAN)
        self.send(f"输入 first={first}\n输入 second={second}", event_id="EvSupp")
        self.tick()
        row = self.state.db.execute("SELECT * FROM goals WHERE id=?", (needs["id"],)).fetchone()
        self.assertEqual(row["status"], "succeeded")
        self.assertEqual(self.task_status(task_id)["status"], "succeeded")
        self.assertEqual(len(self.server.requests), requests_before + 1)
        tasks_before = self.state.db.execute("SELECT count(*) FROM tasks").fetchone()[0]
        self.send(f"输入 first={first}\n输入 second={second}", event_id="EvSupp")
        self.tick()
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM tasks").fetchone()[0],
                         tasks_before)

    def posts_containing(self, needle):
        self.deliver()
        return [p["text"] for p in self.posts if needle in p["text"]]

    def test_a03_invalid_plan_and_unmet_checks_never_report_success(self):
        first = self.write_input("first.txt", "2026-01-05 01:00-02:00 UTC 甲\n")
        self.server.plan({"revision": 1, "steps": [
            {"id": "a", "cap": "unknown@1"}], "checks": []})
        result = self.delegate("未知能力", "--input", f"first={first}")
        self.tick()
        task = self.task_status(result["task_id"])
        self.assertEqual(task["status"], "failed")
        self.assertIn("unknown_capability", task["result"])
        self.assertEqual(len(self.server.requests), 1)  # planner call still charged
        # Plan with report only but requiring both inputs covered -> checks fail.
        plan = {"revision": 1, "steps": [
            {"id": "a", "cap": "report.render@1", "title": "空报告"}],
            "checks": ["both_inputs_covered"]}
        self.server.plan(plan)
        result = self.delegate("直接报告", "--input", f"first={first}")
        self.tick()
        task = self.task_status(result["task_id"])
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["error_code"], "checks_failed")
        self.assertEqual(self.run_show(result["run_id"])["run"]["status"], "failed")
        # Model claim alone cannot replace missing sources: evidence checks fail.
        plan = {"revision": 1, "steps": [
            {"id": "a", "cap": "model.analyze@1", "prompt": "claim done"}],
            "checks": ["both_inputs_covered"]}
        self.server.plan(plan)
        self.server.text("已完成，来源齐全")
        result = self.delegate("声称完成", "--input", f"first={first}")
        self.tick()
        task = self.task_status(result["task_id"])
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["error_code"], "checks_failed")
        self.assertEqual(self.run_show(result["run_id"])["run"]["status"], "failed")
        self.assertNotIn("来源", self.posts[-1]["text"] if self.posts else "")

    def test_a07_model_budget_limits_and_zero_budget_before_planning(self):
        first = self.write_input("first.txt", "2026-01-05 01:00-02:00 UTC 甲\n")
        plan = {"revision": 1, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:first"},
            {"id": "b", "cap": "model.analyze@1", "prompt": "one"},
            {"id": "c", "cap": "model.analyze@1", "prompt": "two"},
        ], "checks": []}
        self.server.plan(plan)
        self.server.text("ANALYSIS-1")
        result = self.delegate("读取并分析", "--input", f"first={first}",
                               "--max-model-calls", "2")
        self.tick()
        task = self.task_status(result["task_id"])
        self.assertEqual(task["status"], "succeeded")
        self.assertIn("部分成果", task["result"])
        show = self.run_show(result["run_id"])
        self.assertEqual(show["run"]["status"], "partial")
        self.assertEqual(show["steps"][2]["error_code"], "budget_exhausted")
        # Planning call (1) + first analyze (2) reached upstream; third did not.
        self.assertEqual(len(self.server.requests), 2)
        used = json.loads(self.state.db.execute(
            "SELECT used FROM runs WHERE id=?", (result["run_id"],)).fetchone()[0])
        self.assertEqual(used["model_calls"], 2)
        # Restarting does not refresh the budget or call again.
        self.tick()
        self.assertEqual(len(self.server.requests), 2)
        # Zero budget blocks before the very first planner request.
        self.server.queue.clear()
        result0 = self.delegate("预算为零", "--max-model-calls", "0")
        self.tick()
        self.assertEqual(self.task_status(result0["task_id"])["status"], "failed")
        self.assertIn("budget_exhausted", self.task_status(result0["task_id"])["result"])
        self.assertEqual(len(self.server.requests), 2)

    def test_a08_paid_route_requires_single_approval_bound_to_step(self):
        first = self.write_input("first.txt", "2026-01-05 01:00-02:00 UTC 甲\n")
        self.write_config(
            candidate=('alias = "P"\nprovider = "p"\nmodel = "m"\ncredential = "KEY_A"\n'
                       'permission = "paid"\npricing = "paid"\nunit_price = 100\n'
                       'currency = "USD"'),
            delegation=(f'enabled = true\nallowed_roots = [{json.dumps(str(self.root))}]\n'
                        'max_model_calls = 3\nmax_amount = 100'))
        plan = {"revision": 1, "steps": [
            {"id": "a", "cap": "model.analyze@1", "prompt": "paid"}], "checks": []}
        path = self.root.parent / "paid.json"
        path.write_text(json.dumps(plan), encoding="utf-8")
        result = self.delegate("收费分析", "--plan-file", str(path),
                               "--input", f"first={first}", "--max-amount", "100")
        self.tick()
        task = self.task_status(result["task_id"])
        self.assertEqual(task["status"], "awaiting_approval")
        self.assertEqual(self.server.requests, [])
        approval = self.state.approval_for_task(result["task_id"], statuses=("pending",))
        self.assertIsNotNone(approval)
        self.assertEqual(approval["amount_cap"], 100)
        self.assertEqual(approval["step_id"], "a")
        # Approve locally once; exactly one paid request is accepted.
        self.call("approval", "approve", str(result["task_id"]))
        self.server.push(completed("PAID-OK"))
        self.tick()
        task = self.task_status(result["task_id"])
        self.assertEqual(task["status"], "succeeded", task)
        self.assertIn("PAID-OK", task["result"])
        self.assertEqual(len(self.server.requests), 1)
        # Replaying the approval or changing the step cannot authorize another call.
        self.assertEqual(self.server.requests[0]["body"]["model"], "m")
        approval = self.state.db.execute(
            "SELECT status FROM approvals WHERE task_id=?", (result["task_id"],)).fetchone()
        self.assertEqual(approval["status"], "consumed")


class RecoveryAndAdjustmentTests(P1Base):
    def test_a04_adjustment_replaces_unstarted_step_and_keeps_completed(self):
        first = self.write_input("first.txt", "2026-01-05 01:00-02:00 UTC 甲\n")
        third = self.write_input("third.txt", "2026-01-05 09:30-10:30 Asia/Shanghai 丙\n")
        plan1 = {"revision": 1, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:first"},
            {"id": "b", "cap": "file.read@1", "input": "ref:second"},
        ], "checks": []}
        plan2 = {"revision": 2, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:first"},
            {"id": "c", "cap": "file.read@1", "input": "ref:third"},
        ], "checks": []}
        self.server.plan(plan1)
        self.server.plan(plan2)
        result = self.delegate("读取两个来源", "--input", f"first={first}",
                               "--input", f"second={self.root / 'missing.txt'}",
                               "--input", f"third={third}")
        # First attempt fails retryably, then two backoff retries.
        for _ in range(3):
            self.tick()
            self.clock.return_value += 61
        show = self.run_show(result["run_id"])
        self.assertEqual(show["run"]["status"], "succeeded", show)
        steps = {s["step_id"]: s for s in show["steps"]}
        self.assertEqual(steps["a"]["attempts"], 1)
        self.assertIn(steps["b"]["status"], ("failed", "skipped"))
        self.assertEqual(steps["c"]["status"], "succeeded")
        self.assertEqual(len(show["adjustments"]), 1)
        self.assertEqual(show["adjustments"][0]["reason"], "file_unavailable")
        plans = self.state.db.execute(
            "SELECT revision,status FROM plans WHERE goal_id=? ORDER BY revision",
            (result["goal_id"],)).fetchall()
        self.assertEqual([tuple(r) for r in plans], [(1, "superseded"), (2, "active")])
        self.assertEqual(len(self.server.requests), 2)
        final = show["result"]["final"]
        self.assertEqual(final["source_ref"], "third")
        # Unauthorized replacement (outside root) yields only the verifiable part.
        outside = self.root.parent / "secret.txt"
        outside.write_text("SECRET_OUTSIDE", encoding="utf-8")
        plan3 = {"revision": 2, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:first"},
            {"id": "c", "cap": "file.read@1", "path": str(outside)},
        ], "checks": []}
        self.server.plan(plan1)
        self.server.plan(plan3)
        result2 = self.delegate("读取不可用来源", "--input", f"first={first}",
                                "--input", f"second={self.root / 'missing.txt'}",
                                "--input", f"third={third}")
        for _ in range(3):
            self.tick()
            self.clock.return_value += 61
        task2 = self.task_status(result2["task_id"])
        self.assertEqual(task2["status"], "succeeded")
        self.assertIn("部分成果", task2["result"])
        self.assertNotIn("SECRET_OUTSIDE", task2["result"])
        show2 = self.run_show(result2["run_id"])
        self.assertEqual(show2["run"]["status"], "partial")
        self.assertEqual(show2["adjustments"], [])
        self.assertEqual(len(self.server.requests), 4)

    def test_a05_no_progress_and_revision_and_step_limits(self):
        first = self.write_input("first.txt", "not a valid schedule\n")
        plan1 = {"revision": 1, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:first"},
            {"id": "b", "cap": "schedule.parse@1", "text": "step:a"},
        ], "checks": []}
        # Adjustment identical to previous plan -> no_progress, stop immediately.
        plan2 = {"revision": 2, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:first"},
            {"id": "b", "cap": "schedule.parse@1", "text": "step:a"},
        ], "checks": []}
        self.server.plan(plan1)
        self.server.plan(plan2)
        result = self.delegate("解析日程", "--input", f"first={first}", "--max-revisions", "2")
        self.tick()
        show = self.run_show(result["run_id"])
        self.assertEqual(show["run"]["status"], "partial")
        self.assertEqual(len(self.server.requests), 2)
        self.assertEqual(show["adjustments"], [])
        self.assertEqual([s["error_code"] for s in show["steps"]][1], "invalid_format")
        # Revision cap 1: one replacement allowed, second failure stops.
        plan2b = {"revision": 2, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:first"},
            {"id": "c", "cap": "schedule.parse@1", "text": "step:a"},
        ], "checks": []}
        self.server.plan(plan1)
        self.server.plan(plan2b)
        result2 = self.delegate("解析日程", "--input", f"first={first}", "--max-revisions", "1")
        self.tick()
        show2 = self.run_show(result2["run_id"])
        self.assertEqual(show2["run"]["status"], "partial")
        self.assertEqual(len(self.server.requests), 4)
        self.assertEqual(len(show2["adjustments"]), 1)
        # Plan with 4 steps and max_steps=3 is rejected before any step runs.
        plan4 = {"revision": 1, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:first"},
            {"id": "b", "cap": "file.read@1", "input": "ref:first"},
            {"id": "c", "cap": "file.read@1", "input": "ref:first"},
            {"id": "d", "cap": "file.read@1", "input": "ref:first"},
        ], "checks": []}
        path = self.root.parent / "four.json"
        path.write_text(json.dumps(plan4), encoding="utf-8")
        result3 = self.delegate("四步任务", "--plan-file", str(path),
                                "--input", f"first={first}", "--max-steps", "3")
        self.tick()
        task3 = self.task_status(result3["task_id"])
        self.assertEqual(task3["status"], "succeeded")
        self.assertIn("部分成果", task3["result"])
        show3 = self.run_show(result3["run_id"])
        self.assertEqual(show3["run"]["status"], "partial")
        self.assertEqual([s["status"] for s in show3["steps"]],
                         ["succeeded", "succeeded", "succeeded", "pending"])
        self.assertEqual(show3["run"]["error_code"], "budget_exhausted")
        self.assertEqual(len(self.server.requests), 4)

    def test_a11_cancel_and_revoked_root_stop_following_actions(self):
        first = self.write_input("first.txt", "2026-01-05 01:00-02:00 UTC 甲\n")
        plan = {"revision": 1, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:first"},
            {"id": "b", "cap": "file.read@1", "input": "ref:missing"}], "checks": []}
        path = self.root.parent / "retry.json"
        path.write_text(json.dumps(plan), encoding="utf-8")
        result = self.delegate("读取", "--plan-file", str(path), "--input", f"first={first}",
                               "--input", f"missing={self.root / 'missing.txt'}")
        self.tick()
        task = self.task_status(result["task_id"])
        self.assertEqual(task["status"], "queued")  # waiting retry, worker released
        self.state.cancel(result["task_id"])
        self.clock.return_value += 120
        self.tick()
        task = self.task_status(result["task_id"])
        self.assertEqual(task["status"], "cancelled")
        show = self.run_show(result["run_id"])
        self.assertEqual(show["steps"][1]["attempts"], 1)
        # Revoking the approved root between windows prevents the next read.
        self.write_config()
        result2 = self.delegate("读取", "--plan-file", str(path), "--input", f"first={first}",
                                "--input", f"missing={self.root / 'missing.txt'}")
        self.tick()  # a succeeds, b starts retry
        self.write_config(delegation=(f'enabled = true\nallowed_roots = [{json.dumps(str(self.root.parent / "empty"))}]\nmax_model_calls = 2'))
        self.clock.return_value += 61
        self.tick()
        self.clock.return_value += 61
        self.tick()
        task2 = self.task_status(result2["task_id"])
        self.assertEqual(task2["status"], "succeeded")
        self.assertIn("部分成果", task2["result"])
        show2 = self.run_show(result2["run_id"])
        self.assertEqual(show2["run"]["status"], "partial")
        self.assertEqual(show2["steps"][1]["error_code"], "path_not_allowed")

    def test_d08_backoff_retry_permanent_deadline_and_byte_budget(self):
        first = self.write_input("first.txt", "a" * 60)
        second = self.write_input("second.txt", "b" * 50)
        plan = {"revision": 1, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:first"},
            {"id": "b", "cap": "file.read@1", "input": "ref:second"}], "checks": []}
        path = self.root.parent / "bytes.json"
        path.write_text(json.dumps(plan), encoding="utf-8")
        result = self.delegate("读取两个文件", "--plan-file", str(path),
                               "--input", f"first={first}", "--input", f"second={second}",
                               "--max-bytes", "100")
        self.tick()
        task = self.task_status(result["task_id"])
        self.assertEqual(task["status"], "succeeded")
        self.assertIn("部分成果", task["result"])
        show = self.run_show(result["run_id"])
        self.assertEqual(show["steps"][1]["error_code"], "budget_exhausted")
        used = json.loads(self.state.db.execute(
            "SELECT used FROM runs WHERE id=?", (result["run_id"],)).fetchone()[0])
        self.assertEqual(used["bytes"], 60)
        # Retry schedule: 3 attempts total with 30/60 second waits; restart does not reset.
        plan_retry = {"revision": 1, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:missing"}], "checks": []}
        path_retry = self.root.parent / "retryplan.json"
        path_retry.write_text(json.dumps(plan_retry), encoding="utf-8")
        result2 = self.delegate("读缺失文件", "--plan-file", str(path_retry),
                                "--input", f"missing={self.root / 'nope.txt'}")
        self.tick()
        row = self.state.db.execute("SELECT * FROM run_steps WHERE run_id=?",
                                    (result2["run_id"],)).fetchone()
        self.assertEqual((row["attempts"], row["status"]), (1, "waiting_retry"))
        self.assertEqual(row["next_attempt_at"], self.clock.return_value + 30)
        self.clock.return_value += 29
        self.tick()
        self.assertEqual(self.state.db.execute(
            "SELECT attempts FROM run_steps WHERE run_id=?", (result2["run_id"],)).fetchone()[0], 1)
        self.clock.return_value += 1
        self.tick()
        row = self.state.db.execute("SELECT * FROM run_steps WHERE run_id=?",
                                    (result2["run_id"],)).fetchone()
        self.assertEqual((row["attempts"], row["next_attempt_at"]),
                         (2, self.clock.return_value + 60))
        self.clock.return_value += 60
        self.tick()
        row = self.state.db.execute("SELECT * FROM run_steps WHERE run_id=?",
                                    (result2["run_id"],)).fetchone()
        self.assertEqual((row["attempts"], row["status"]), (3, "failed"))
        self.assertEqual(self.task_status(result2["task_id"])["status"], "failed")

    def test_d09_restart_after_committed_step_reuses_evidence(self):
        first = self.write_input("first.txt", "2026-01-05 01:00-02:00 UTC 甲\n")
        plan = {"revision": 1, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:first"},
            {"id": "b", "cap": "file.read@1", "input": "ref:missing"}], "checks": []}
        path = self.root.parent / "restart.json"
        path.write_text(json.dumps(plan), encoding="utf-8")
        result = self.delegate("读取", "--plan-file", str(path), "--input", f"first={first}",
                               "--input", f"missing={self.root / 'missing.txt'}")
        self.tick()
        # Simulate a crash while waiting for retry: restart the worker.
        self.clock.return_value += 61
        self.state.db.execute("UPDATE tasks SET status='running', started=? WHERE id=?",
                              (self.clock.return_value, result["task_id"]))
        self.state.db.execute("UPDATE runs SET status='running' WHERE id=?", (result["run_id"],))
        self.state.db.execute("""UPDATE run_steps SET status='running' WHERE run_id=?
            AND step_id='b'""", (result["run_id"],))
        self.tick()
        show = self.run_show(result["run_id"])
        steps = {s["step_id"]: s for s in show["steps"]}
        self.assertEqual(steps["a"]["attempts"], 1)
        self.assertGreaterEqual(steps["b"]["attempts"], 2)
        self.assertEqual(steps["a"]["status"], "succeeded")

    def test_d10_model_reservation_after_crash_needs_review(self):
        first = self.write_input("first.txt", "data\n")
        plan = {"revision": 1, "steps": [
            {"id": "a", "cap": "model.analyze@1", "prompt": "hello"}], "checks": []}
        path = self.root.parent / "modelcrash.json"
        path.write_text(json.dumps(plan), encoding="utf-8")
        result = self.delegate("分析", "--plan-file", str(path), "--input", f"first={first}")
        # Simulate a crash while the model step was running and a request was reserved.
        self.state.db.execute("UPDATE tasks SET status='running', started=? WHERE id=?",
                              (self.clock.return_value, result["task_id"]))
        self.state.db.execute("UPDATE runs SET status='running' WHERE id=?", (result["run_id"],))
        self.state.db.execute("UPDATE run_steps SET status='running',attempts=1 WHERE run_id=?",
                              (result["run_id"],))
        with self.state.write_transaction():
            self.state.db.execute("""INSERT INTO transport_requests
                (request_id,task_id,run_id,step_id,candidate_alias,provider,model,pool_key,
                 wire_api,stream,idempotency_key,phase,status,reserved_amount,currency,created,updated)
                VALUES ('req_crash',?,?, 'a','A','p','m','p:KEY_A','responses',0,'k','sending',
                'unknown',0,'USD',?,?)""", (result["task_id"], result["run_id"],
                                            self.clock.return_value, self.clock.return_value))
        self.tick()
        show = self.run_show(result["run_id"])
        self.assertEqual(show["run"]["status"], "needs_review")
        self.assertEqual(self.task_status(result["task_id"])["status"], "interrupted")
        self.assertEqual(self.server.requests, [])


class SavedPlanAndRuleTests(P1Base):
    def _save_plan(self):
        first = self.write_input("first.txt", "2026-01-05 01:00-02:00 UTC 甲\n")
        second = self.write_input("second.txt", "2026-01-05 09:30-10:30 Asia/Shanghai 乙\n")
        self.server.plan(SCHEDULE_PLAN)
        result = self.delegate("比较两份活动日程", "--input", f"first={first}",
                               "--input", f"second={second}")
        self.tick()
        self.assertEqual(self.run_show(result["run_id"])["run"]["status"], "succeeded")
        saved = json.loads(self.call("plan", "save", str(result["run_id"]), "--name", "日程比较"))
        return result, saved["saved_plan_id"], first, second

    def test_a09_save_plan_reuse_and_periodic_rule(self):
        result, saved_id, first, second = self._save_plan()
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM delegation_rules").fetchone()[0], 0)
        # Reuse with new inputs; same saved plan, different data.
        second2 = self.write_input("second2.txt", "2026-01-05 10:00-11:00 Asia/Shanghai 乙\n")
        reused = self.delegate("再次比较", "--saved-plan", str(saved_id),
                               "--input", f"first={first}", "--input", f"second={second2}")
        self.tick()
        task = self.task_status(reused["task_id"])
        self.assertEqual(task["status"], "succeeded")
        self.assertIn("冲突数：0", task["result"])
        self.assertNotEqual(reused["run_id"], result["run_id"])
        # Explicit periodic request after saving creates one rule, no immediate run.
        before_tasks = self.state.db.execute("SELECT count(*) FROM tasks").fetchone()[0]
        self.send("从下周一开始，每周一北京时间九点只把变化告诉我")
        self.deliver()
        rules = self.state.db.execute("SELECT * FROM delegation_rules").fetchall()
        self.assertEqual(len(rules), 1)
        rule = rules[0]
        self.assertEqual((rule["timezone"], rule["kind"], rule["spec"]),
                         ("Asia/Shanghai", "cron", "0 9 * * 1"))
        self.assertEqual(rule["notify_conditions"], "changes")
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM tasks").fetchone()[0],
                         before_tasks)
        # Next due is a Monday 09:00 in Asia/Shanghai after now.
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        local = datetime.fromtimestamp(rule["next_due"], timezone.utc).astimezone(
            ZoneInfo("Asia/Shanghai"))
        self.assertEqual((local.weekday(), local.hour, local.minute), (0, 9, 0))
        replies = [p["text"] for p in self.posts if "周期规则" in p["text"]]
        self.assertEqual(len(replies), 1)
        for expected in (f"#{rule['id']}", "Asia/Shanghai", "下次运行", "暂停"):
            self.assertIn(expected, replies[0])
        # Duplicate event replay does not create another rule.
        self.send("从下周一开始，每周一北京时间九点只把变化告诉我", event_id="EvDup")
        self.send("从下周一开始，每周一北京时间九点只把变化告诉我", event_id="EvDup")
        self.assertEqual(self.state.db.execute(
            "SELECT count(*) FROM delegation_rules").fetchone()[0], 1)

    def test_a10_rule_pause_resume_permissions_and_validation(self):
        self._save_plan()
        # Missing time -> no rule created, clear reply.
        self.send("以后每周一检查变化")
        self.deliver()
        self.assertEqual(self.state.db.execute(
            "SELECT count(*) FROM delegation_rules").fetchone()[0], 0)
        self.assertTrue(any("周期委托缺少条件" in p["text"] for p in self.posts))
        # Create rule with a plan that reads a file; pause prevents materialization.
        data = self.write_input("items.json", json.dumps([{"id": 1, "v": "a"}]))
        plan = {"revision": 1, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:data"},
            {"id": "b", "cap": "json.parse@1", "text": "step:a"}], "checks": []}
        saved = self.delegate("定时检查清单", "--plan-file", self._write_plan_file("ruleplan.json", plan),
                              "--input", f"data={data}")
        # Build saved plan from explicit run.
        self.tick()
        saved_id = json.loads(self.call("plan", "save", str(saved["run_id"])))["saved_plan_id"]
        periodic = delegation.parse_periodic("每天上午九点北京时间", "UTC")
        rule = delegation.create_rule_from_saved_plan(
            self.state, "U1", "A1:T1:U1:B1", saved_id, periodic, now=self.clock.return_value)
        # Inputs are needed for saved-plan rule windows; store them on the rule.
        self.state.db.execute("UPDATE delegation_rules SET inputs=? WHERE id=?",
                              (json.dumps({"data": data}), rule["id"]))
        due = rule["next_due"]
        self.state.db.execute("UPDATE delegation_rules SET next_due=? WHERE id=?", (due, rule["id"]))
        self.clock.return_value = due
        self.tick()
        runs = self.state.db.execute(
            "SELECT * FROM runs WHERE rule_id=? ORDER BY id", (rule["id"],)).fetchall()
        self.assertEqual(len(runs), 1)
        # Pause: no new window is materialized.
        delegation.rule_action(self.state, rule["id"], "pause", now=self.clock.return_value)
        self.clock.return_value = due + 86400 * 2
        self.tick()
        self.assertEqual(self.state.db.execute(
            "SELECT count(*) FROM runs WHERE rule_id=?", (rule["id"],)).fetchone()[0], 1)
        # Resume starts from the next window without catching up.
        resumed = delegation.rule_action(self.state, rule["id"], "resume",
                                         now=self.clock.return_value)
        self.assertGreater(resumed["next_due"], self.clock.return_value)
        # Revoking the approved root blocks the next window's read.
        self.write_config(delegation=(f'enabled = true\nallowed_roots = [{json.dumps(str(self.root.parent / "none"))}]\nmax_model_calls = 2'))
        self.clock.return_value = resumed["next_due"]
        self.tick()
        runs = self.state.db.execute(
            "SELECT * FROM runs WHERE rule_id=? ORDER BY id", (rule["id"],)).fetchall()
        self.assertEqual(len(runs), 2)
        task = self.state.db.execute("SELECT * FROM tasks WHERE id=?",
                                     (runs[-1]["task_id"],)).fetchone()
        self.assertEqual(task["status"], "failed")
        self.assertIn("path_not_allowed", task["result"] or "")

    def _write_plan_file(self, name, plan):
        path = self.root.parent / name
        path.write_text(json.dumps(plan), encoding="utf-8")
        return str(path)

    def test_d02_d03_d04_triggers_business_key_windows_and_dedupe(self):
        data = self.write_input("data.json", json.dumps([{"id": 1, "v": "a"}]))
        plan = {"revision": 1, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:data"},
            {"id": "b", "cap": "json.parse@1", "text": "step:a"}], "checks": []}
        path = self._write_plan_file("win.json", plan)
        result = self.delegate("读取清单", "--plan-file", path, "--input", f"data={data}")
        self.tick()
        saved_id = json.loads(self.call("plan", "save", str(result["run_id"])))["saved_plan_id"]
        window = 1800000100.0
        # CLI manual trigger with explicit window.
        first = self.delegate("窗口触发", "--saved-plan", str(saved_id),
                              "--input", f"data={data}", "--window-start", str(window),
                              "--window-end", str(window), "--request-id", "cli-1")
        self.assertEqual(first["status"], "queued")
        # Replay with another request id/parameter order -> same business key/run.
        second = self.delegate("窗口触发", "--saved-plan", str(saved_id),
                               "--input", f"data={data}", "--window-start", str(window),
                               "--window-end", str(window), "--request-id", "cli-2")
        self.assertTrue(second["reused"])
        self.assertEqual(second["run_id"], first["run_id"])
        # Slack manual trigger for same owner/window/plan -> same run.
        self.send(f"执行方案 #{saved_id} 窗口 {int(window)}\n输入 data={data}")
        self.assertEqual(self.state.db.execute(
            "SELECT count(*) FROM runs WHERE id=?", (first["run_id"],)).fetchone()[0], 1)
        self.assertEqual(self.state.db.execute(
            "SELECT count(*) FROM runs WHERE saved_plan_id=?", (saved_id,)).fetchone()[0], 1)
        self.deliver()
        self.assertTrue(any("已复用运行" in p["text"] for p in self.posts))
        # Different window -> distinct run; same text manual no-window requests are distinct.
        other = self.delegate("窗口触发", "--saved-plan", str(saved_id),
                              "--input", f"data={data}", "--window-start", str(window + 60),
                              "--window-end", str(window + 60), "--request-id", "cli-3")
        self.assertNotEqual(other["run_id"], first["run_id"])
        manual_a = self.delegate("读取清单", "--plan-file", path, "--input", f"data={data}",
                                 "--request-id", "m1")
        manual_b = self.delegate("读取清单", "--plan-file", path, "--input", f"data={data}",
                                 "--request-id", "m2")
        self.assertNotEqual(manual_a["run_id"], manual_b["run_id"])
        # Missed windows are materialized once each in order and never duplicated.
        periodic = {"kind": "every", "spec": "60", "timezone": "UTC", "next_after": None}
        start = window + 1000
        rule = delegation.create_rule_from_saved_plan(
            self.state, "U1", "A1:T1:U1:B1", saved_id, periodic, now=start)
        self.state.db.execute("UPDATE delegation_rules SET inputs=?, next_due=? WHERE id=?",
                              (json.dumps({"data": data}), start, rule["id"]))
        self.clock.return_value = start + 125
        self.tick()
        rows = self.state.db.execute(
            "SELECT window_start FROM runs WHERE rule_id=? ORDER BY window_start",
            (rule["id"],)).fetchall()
        self.assertEqual([r[0] for r in rows], [start, start + 60, start + 120])
        next_due = self.state.db.execute(
            "SELECT next_due FROM delegation_rules WHERE id=?", (rule["id"],)).fetchone()[0]
        self.assertEqual(next_due, start + 180)
        self.tick()
        self.assertEqual(self.state.db.execute(
            "SELECT count(*) FROM runs WHERE rule_id=?", (rule["id"],)).fetchone()[0], 3)

    def test_d11_d13_result_contract_diff_baseline_and_late_window(self):
        data = self.write_input("data.json", json.dumps([{"id": 1, "v": "a"}]))
        plan = {"revision": 1, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:data"},
            {"id": "b", "cap": "json.parse@1", "text": "step:a"}], "checks": []}
        path = self._write_plan_file("diff.json", plan)
        result = self.delegate("读取清单", "--plan-file", path, "--input", f"data={data}")
        self.tick()
        show = self.run_show(result["run_id"])
        contract = show["result"]
        for key in ("schema", "run_id", "goal", "plan_revision", "adjustments", "window",
                    "steps", "coverage", "items", "diff", "evidence", "error_code",
                    "next_action", "attempt_refs", "delivery"):
            self.assertIn(key, contract)
        self.assertEqual(contract["coverage"], "complete")
        self.assertEqual(contract["next_action"], "none")
        self.assertTrue(contract["evidence"][0]["sha256"])
        self.assertTrue(contract["evidence"][0]["observed_at"])
        saved_id = json.loads(self.call("plan", "save", str(result["run_id"])))["saved_plan_id"]
        periodic = {"kind": "every", "spec": "60", "timezone": "UTC", "next_after": None}
        base = 1800001000.0
        rule = delegation.create_rule_from_saved_plan(
            self.state, "U1", "A1:T1:U1:B1", saved_id, periodic, now=base)
        self.state.db.execute("UPDATE delegation_rules SET inputs=?, next_due=? WHERE id=?",
                              (json.dumps({"data": data}), base, rule["id"]))
        # Window 1: baseline A.
        self.clock.return_value = base
        self.tick()
        # Window 2: added item B -> change notification.
        self.write_input("data.json", json.dumps([{"id": 1, "v": "a"}, {"id": 2, "v": "b"}]))
        self.clock.return_value = base + 60
        self.tick()
        run2 = self.state.db.execute(
            "SELECT * FROM runs WHERE rule_id=? ORDER BY window_start DESC LIMIT 1",
            (rule["id"],)).fetchone()
        res2 = json.loads(run2["result"])
        self.assertTrue(res2["diff"]["changed_any"])
        self.assertEqual(len(res2["diff"]["added"]), 1)
        task2 = self.task_status(run2["task_id"])
        self.assertIn("新增", task2["result"])
        baseline = self.state.db.execute(
            "SELECT snapshot FROM run_baselines WHERE key=?", (f"rule:{rule['id']}",)).fetchone()[0]
        self.assertIn('"id": 2', baseline)
        # A late older window (base - 60) with old content must not roll back baseline.
        delegation.rule_action(self.state, rule["id"], "pause", now=base + 120)
        self.write_input("data.json", json.dumps([{"id": 1, "v": "a"}]))
        late = delegation.submit_goal(
            self.state, read_config(self.home), self.home, owner="U1",
            binding="A1:T1:U1:B1", channel=None, thread_ts=None, request_text="late",
            goal_text="late", intent="execute", inputs={"data": data},
            window_start=base - 60, window_end=base - 60, saved_plan_id=saved_id,
            rule_id=rule["id"], now=base + 120)
        self.clock.return_value = base + 120
        self.tick()
        show_late = self.run_show(late["run_id"])
        self.assertTrue(show_late["result"]["diff"]["late"])
        self.assertIn("迟到窗口已归档", self.task_status(late["task_id"])["result"])
        baseline_after = self.state.db.execute(
            "SELECT snapshot FROM run_baselines WHERE key=?", (f"rule:{rule['id']}",)).fetchone()[0]
        self.assertEqual(baseline_after, baseline)


if __name__ == "__main__":
    unittest.main()
