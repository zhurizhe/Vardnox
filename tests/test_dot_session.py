"""Dot intake/session acceptance: durable effects and visible delivery are the oracle."""

import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from vardnox import slack
from vardnox.core import outbox
from vardnox.core.governance import read_config
from vardnox.core.policy import Policy, load_policy, utc_day
from vardnox.core.state import State
from vardnox.dot import session, store
from vardnox.dot.tools import Toolbox
from vardnox.editions.app_server import NativeError, Reply
from vardnox.home import initialize


DOT = '''execution_enabled = true
timeout_seconds = 30
[dot]
enabled = true
model = "gpt-5"
base_url = "http://127.0.0.1:9999/v1"
billing = "local"
[harness]
name = "codex"
executable = "codex"
[policy]
daily_call_limit = 20
[slack]
enabled = true
app_id = "A1"
team_id = "T1"
user_id = "U1"
channel_ids = ["C1"]
'''


class DotTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        initialize(self.home)
        self.config_path = self.home / "config.toml"
        self.config_path.write_text(DOT)
        self.state = State(self.home)
        self.addCleanup(self.state.db.close)
        slack._prepare(self.state)
        self.bridge = slack.Bridge(self.home, slack.load_slack_config(read_config(self.home)), "B1")
        self.owner = store.owner_key(("A1", "T1", "U1", "B1"), "D1")
        self.calls = []
        self.answer = "visible answer"
        self.hook = None

    def fake_server(self, home, config, role, owner):
        test = self
        class Server:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def turn(self, text, thread, specs, instructions, dispatch, timeout, **kwargs):
                test.assertFalse(test.state.db.in_transaction)
                test.calls.append((text, thread, specs, instructions, owner))
                thread = thread or "native-" + str(len(test.calls))
                kwargs["on_start"](thread, "turn-" + str(len(test.calls)))
                status = dispatch("vardnox_status", {}, "native-call")
                test.assertIn("observed_at", status)
                if test.hook:
                    test.hook(kwargs["control"])
                return Reply(thread, "turn-" + str(len(test.calls)), test.answer)
        return Server()

    def process(self):
        with patch.object(session.native, "open_server", side_effect=self.fake_server):
            return session.process_one(self.home, self.state)

    def intake(self, text, event=None, scope="main", owner=None):
        return store.ingest(self.home, self.state, owner or self.owner, scope,
                            event or "event-" + str(time.time_ns()), text, thread_ts="100.1")

    def row(self, ident):
        return self.state.db.execute("SELECT * FROM dot_inbox WHERE id=?", (ident,)).fetchone()

    def confirm(self, ident):
        outbox.mark_sent(self.state.db, self.row(ident)["delivery_id"], "200.1", time.time())

    def test_schema_is_opt_in_and_existing_requires_explicit_migration(self):
        self.assertEqual(self.state.db.execute("PRAGMA user_version").fetchone()[0], 10)
        other = self.home / "legacy"
        initialize(other)
        old = State(other)
        self.assertEqual(old.db.execute("PRAGMA user_version").fetchone()[0], 7)
        ident = old.enqueue("legacy original", time.time())
        old.db.close()
        (other / "config.toml").write_text(DOT)
        with self.assertRaisesRegex(RuntimeError, "explicit v8"):
            State(other)
        migrated = State(other, dot_migrate=True)
        self.addCleanup(migrated.db.close)
        self.assertEqual(migrated.db.execute("SELECT task FROM tasks WHERE id=?", (ident,)).fetchone()[0], "legacy original")
        with patch("vardnox.core.state.CURRENT_SCHEMA", 7), self.assertRaisesRegex(RuntimeError, "newer"):
            State(other)

    def test_verbatim_ingress_dedupe_and_no_business_effect(self):
        raw = '  不要上网，含“变化”的只是引文\n<https://example.org|原文> &amp; 原样  '
        event = {"text": raw, "user": "U1", "channel": "D1", "ts": "100.1"}
        with self.state.write_transaction():
            self.bridge._route(self.state, "Ev1", event)
            self.bridge._route(self.state, "Ev1", event)
        self.process()
        self.assertEqual(self.calls[0][0], raw)
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM dot_inbox").fetchone()[0], 1)
        for table in ("tasks", "goals", "runs", "schedules", "delegation_rules"):
            self.assertEqual(self.state.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    def test_exact_controls_offline_but_natural_question_uses_native(self):
        self.config_path.write_text(DOT.replace("execution_enabled = true", "execution_enabled = false"))
        for text in ("状态", "状态 #99", "新对话", "中断", "补充 当前约束"):
            ident = self.intake(text)
            self.assertEqual(self.row(ident)["status"], "control")
        with patch.object(session.native, "open_server") as app:
            self.assertIsNone(session.process_one(self.home, self.state))
            app.assert_not_called()
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM dot_attempts").fetchone()[0], 0)
        self.config_path.write_text(DOT)
        self.intake("可以看看现在是什么状态吗？")
        self.process()
        self.assertEqual(self.calls[0][0], "可以看看现在是什么状态吗？")

    def test_only_confirmed_full_reply_can_resume(self):
        first = self.intake("first")
        self.process()
        self.confirm(first)
        self.intake("follow-up")
        self.process()
        self.assertEqual(self.calls[1][1], "native-1")
        self.intake("after unconfirmed")
        self.process()
        self.assertIsNone(self.calls[2][1])
        self.assertIn("Conversation gap", self.calls[2][3])

    def test_truncated_hidden_tail_is_never_resumed_or_handed_off(self):
        self.answer = "x" * 4100 + "SECRET-HIDDEN-TAIL"
        ident = self.intake("long answer")
        self.process()
        self.confirm(ident)
        self.assertNotIn("SECRET-HIDDEN-TAIL", self.row(ident)["response"])
        self.assertLessEqual(len(self.row(ident)["response"]), 4000)
        self.intake("continue")
        self.process()
        self.assertIsNone(self.calls[-1][1])
        self.assertNotIn("SECRET-HIDDEN-TAIL", str(self.calls[-1]))

    def test_scope_branch_and_permission_fingerprint_isolation(self):
        first = self.intake("main")
        self.process()
        self.confirm(first)
        thread = self.intake("thread", scope="thread:100.1")
        self.process()
        self.confirm(thread)
        self.assertIsNone(self.calls[-1][1])
        self.intake("新对话")
        ident = self.intake("new branch")
        self.process()
        self.confirm(ident)
        self.assertIsNone(self.calls[-1][1])
        (self.home / "constitution/CONSTITUTION.md").write_text("Changed narrower permissions.")
        self.intake("after changed rules")
        self.process()
        self.assertIsNone(self.calls[-1][1])

    def test_wrong_identity_and_channels_receive_nothing(self):
        for channel, user in (("C1", "U1"), ("D1", "U2")):
            self.bridge._route(self.state, "Ev" + channel + user,
                {"text": "状态", "channel": channel, "user": user, "ts": "100.1"})
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM dot_inbox").fetchone()[0], 0)
        owner = store.owner_key(("A1", "T1", "U2", "B1"), "D1")
        with self.assertRaises(ValueError):
            self.intake("状态", owner=owner)

    def test_tools_filter_ownership_and_reject_model_supplied_identity(self):
        own, other = self.state.enqueue("mine", 0), self.state.enqueue("other", 0)
        self.state.db.execute("INSERT INTO dot_owners VALUES('task',?,?,?)", (own, self.owner, "main"))
        toolbox = Toolbox(self.home, self.state, self.owner, "main")
        self.assertEqual([r["id"] for r in toolbox.dispatch("vardnox_tasks", {}, "c")["tasks"]], [own])
        self.assertEqual(toolbox.dispatch("vardnox_tasks", {"id": other}, "c")["tasks"], [])
        with self.assertRaises(ValueError):
            toolbox.dispatch("vardnox_tasks", {"owner": self.owner}, "c")
        self.assertEqual(Toolbox(self.home, self.state, self.owner, "another").tasks()["tasks"], [])

    def test_execution_and_budget_blocks_do_not_call_native(self):
        self.config_path.write_text(DOT.replace("daily_call_limit = 20", "daily_call_limit = 1"))
        self.intake("one")
        self.process()
        self.intake("two")
        self.process()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(Policy(self.state.db, 'chat').used(utc_day(time.time())), 1)
        self.assertEqual(self.row(2)["error"], "policy_blocked")
        # The background reservation observes the same charged day.
        task = self.state.enqueue("background", 0)
        self.state.db.execute("UPDATE tasks SET status='running' WHERE id=?", (task,))
        with self.state.write_transaction():
            self.assertIs(self.state.policy.reserve_for_candidate(task, time.time()), False)
        self.config_path.write_text(DOT.replace("execution_enabled = true", "execution_enabled = false"))
        self.intake("disabled")
        self.process()
        self.assertEqual(len(self.calls), 1)

    def test_control_targets_active_scope_only(self):
        actions = []
        def hook(control):
            self.intake("中断", scope="unrelated")
            self.assertIsNone(control())
            self.intake("补充 限制条件")
            actions.append(control())
            self.intake("中断")
            actions.append(control())
            self.assertIsNone(control())
        self.hook = hook
        self.intake("running")
        self.process()
        self.assertEqual(actions, [("steer", "限制条件"), "interrupt"])

    def test_model_failure_after_commit_reports_actual_effect_no_replay(self):
        self.config_path.write_text(DOT.replace('[dot]', '[dot]\npermissions=["schedules"]'))
        ident = self.intake("取消后再做另一件事")
        def crash(control):
            box = Toolbox(self.home,self.state,self.owner,"main",inbox_id=ident,branch=1)
            box.dispatch("vardnox_schedule_create", dict(task="x",kind="cron",timezone="UTC",spec="0 9 * * *"),"c")
            box.dispatch("vardnox_schedule_update", dict(id=1,version=1,action="cancel"),"d")
            raise NativeError("process_exit")
        self.hook = crash
        self.process()
        self.assertEqual(self.row(ident)["status"],"failed")
        self.assertIn("排期 #1",self.row(ident)["response"])
        self.assertIn("cancelled",self.row(ident)["response"])
        self.assertIsNone(self.process())
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM dot_operations").fetchone()[0],2)

    def test_unavailable_never_falls_back(self):
        self.intake("每天九点执行方案 #1，先不要执行")
        with patch.object(session.native, "open_server", side_effect=NativeError("quota")):
            session.process_one(self.home, self.state)
        self.assertEqual(self.row(1)["error"], "quota")
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)

    def test_delivery_requires_ok_and_exact_channel_and_never_replays(self):
        ident = self.intake("one")
        self.process()
        web = Mock()
        web.chat_postMessage.return_value = {"ok": True, "channel": "D2", "ts": "200.1"}
        self.bridge.deliver_one(self.state, web)
        delivery = self.state.db.execute("SELECT * FROM deliveries WHERE id=?", (self.row(ident)["delivery_id"],)).fetchone()
        self.assertEqual(delivery["state"], "unconfirmed")
        self.bridge.deliver_one(self.state, web)
        self.assertEqual(web.chat_postMessage.call_count, 1)
        self.assertFalse(web.chat_postMessage.call_args.kwargs["unfurl_links"])

    def test_old_pending_delivery_is_not_replayed(self):
        outbox.create_delivery(self.state.db, task_id=None, event_id="old",
            binding=("A1", "T1", "U1", "B1"), channel="D1", thread_ts="1.1",
            category="query", payload="old private reply")
        web = Mock()
        self.bridge.deliver_one(self.state, web)
        web.chat_postMessage.assert_not_called()

    def test_acknowledged_changed_body_is_saved_and_cannot_resume(self):
        ident = self.intake("one")
        self.process()
        web = Mock()
        web.chat_postMessage.return_value = {"ok": True, "channel": "D1", "ts": "200.1",
                                             "message": {"text": "actually visible partial body"}}
        self.bridge.deliver_one(self.state, web)
        self.assertEqual(self.row(ident)["response"], "actually visible partial body")
        self.intake("continue")
        self.process()
        self.assertIsNone(self.calls[-1][1])

    def test_local_input_shares_the_same_path(self):
        ident = store.local_input(self.home, self.state, "  quoted\n原文  ", event_id="stable")
        self.assertEqual(store.local_input(self.home, self.state, "retry", event_id="stable"), ident)
        self.process()
        self.assertEqual(self.calls[0][0], "  quoted\n原文  ")


@unittest.skipUnless(os.environ.get("VARDNOX_TEST_CODEX"), "real Codex binary not selected")
class NativeSessionTests(unittest.TestCase):
    setUp = DotTests.setUp
    intake = DotTests.intake
    row = DotTests.row
    confirm = DotTests.confirm

    def test_revoked_memory_absent_from_native_receipt_requests(self):
        from test_dot_native import loopback
        endpoint = loopback(self, self.home / "fixture-profile")
        endpoint.tool = 'vardnox_receipts'
        config = DOT.replace('executable = "codex"', 'executable = ' + json.dumps(os.environ['VARDNOX_TEST_CODEX']))
        config = config.replace('127.0.0.1:9999', f'127.0.0.1:{endpoint.server_port}')
        self.config_path.write_text(config.replace('[dot]', '[dot]\npermissions=["memory"]'))
        marker = 'private-' + os.urandom(12).hex()
        for version, action, evidence in [(0, 'set', marker), (1, 'withdraw', 'withdraw')]:
            ident = self.intake(evidence)
            self.state.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (ident,))
            box = Toolbox(self.home, self.state, self.owner, 'main', inbox_id=ident, branch=1)
            args = dict(key='sample', version=version, action=action, evidence=evidence)
            if not version:
                args['value'] = marker
            box.dispatch('vardnox_memory_change', args, 'write')
            self.state.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (ident,))
        self.config_path.write_text(config)
        self.intake('新对话')
        ident = self.intake('查询操作回执')
        with patch.dict(os.environ, {'VARDNOX_DOT_KEY': 'synthetic-loopback-only'}):
            session.process_one(self.home, self.state)
        self.assertEqual(self.row(ident)['status'], 'completed')
        self.assertEqual(len(endpoint.requests), 2)
        self.assertIn('receipts', str(endpoint.requests[-1]['input'][-1]))
        self.assertFalse(any(marker in json.dumps(r) for r in endpoint.requests))

    def test_native_session_tool_resume_and_isolation(self):
        from test_dot_native import loopback
        endpoint = loopback(self, self.home / "fixture-profile")
        binary = os.environ["VARDNOX_TEST_CODEX"]
        self.config_path.write_text(DOT.replace('executable = "codex"', "executable = " + json.dumps(binary))
                                   .replace("127.0.0.1:9999", f"127.0.0.1:{endpoint.server_port}"))
        for text in ("  引文：不要执行 #17\n<https://example.org>  ", "刚才那个？"):
            ident = self.intake(text)
            with patch.dict(os.environ, {"VARDNOX_DOT_KEY": "synthetic-loopback-only"}):
                session.process_one(self.home, self.state)
            self.assertEqual(self.row(ident)["status"], "completed", dict(self.row(ident)))
            self.assertEqual(self.row(ident)["response"], endpoint.reply)
            usage = Toolbox(self.home, self.state, self.owner, "main").usage(inbox=ident)
            self.assertEqual(usage['reservations'], 1)
            self.assertEqual(usage['upstream']['requests'], 2)
            self.assertEqual(usage['upstream']['observed_input_tokens'], 14)
            self.assertEqual(usage['upstream']['observed_output_tokens'], 6)
            self.assertEqual(usage['upstream']['usage_unknown_requests'], 0)
            self.confirm(ident)
            self.assertEqual(endpoint.requests[-2]["input"][-1]["content"][0]["text"], text)
        self.assertEqual(self.row(1)["native_thread"], self.row(2)["native_thread"])
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)
        self.assertIn("provider_balance", str(endpoint.requests[-1]["input"][-1]))

    def test_native_truncated_answer_never_enters_next_request(self):
        from test_dot_native import loopback
        endpoint = loopback(self, self.home / "fixture-profile")
        binary = os.environ["VARDNOX_TEST_CODEX"]
        self.config_path.write_text(DOT.replace('executable = "codex"', "executable = " + json.dumps(binary))
                                   .replace("127.0.0.1:9999", f"127.0.0.1:{endpoint.server_port}"))
        hidden = "HIDDEN-" + os.urandom(12).hex()
        endpoint.reply = "x" * 4100 + hidden
        first = self.intake("long answer")
        with patch.dict(os.environ, {"VARDNOX_DOT_KEY": "synthetic-loopback-only"}):
            session.process_one(self.home, self.state)
        self.assertEqual(self.row(first)["status"], "completed")
        self.confirm(first)
        self.assertNotIn(hidden, self.row(first)["response"])
        endpoint.reply = "short visible answer"
        second = self.intake("continue with visible context")
        with patch.dict(os.environ, {"VARDNOX_DOT_KEY": "synthetic-loopback-only"}):
            session.process_one(self.home, self.state)
        self.assertEqual(self.row(second)["status"], "completed")
        self.assertNotEqual(self.row(first)["native_thread"], self.row(second)["native_thread"])
        self.assertNotIn(hidden, json.dumps(endpoint.requests[-2:]))


if __name__ == "__main__":
    unittest.main()
