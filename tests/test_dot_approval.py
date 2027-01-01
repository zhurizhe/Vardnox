"""Approval is an authenticated message about a frozen action, outside the model."""
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock

from test_dot_session import DOT
from vardnox import slack
from vardnox.core.governance import read_config
from vardnox.core.state import State
from vardnox.dot import store
from vardnox.dot.tools import Toolbox
from vardnox.home import initialize


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        initialize(self.home)
        self.path = self.home / 'config.toml'
        self.path.write_text(DOT.replace('[dot]', '[dot]\npermissions=["tasks","schedules"]\nconfirm=["tasks"]'))
        self.state = State(self.home)
        self.db = self.state.db
        self.addCleanup(self.db.close)
        slack._prepare(self.state)
        self.bridge = slack.Bridge(self.home, slack.load_slack_config(read_config(self.home)), "B1")
        self.web = Mock()
        self.web.chat_postMessage.return_value = {"ok": True, "channel": "D1", "ts": "103.1"}
        self.owner = store.owner_key(self.bridge.binding, "D1")
        self.ident = store.ingest(self.home, self.state, self.owner, "main", "EvA", "新任务", thread_ts="100.1")
        self.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (self.ident,))
        self.box = Toolbox(self.home, self.state, self.owner, "main", inbox_id=self.ident, branch=1)

    def drain(self):
        for _ in range(30):
            if not self.db.execute("SELECT 1 FROM deliveries WHERE state='pending'").fetchone():
                return
            self.bridge.deliver_one(self.state, self.web)
        self.fail("undelivered receipts")

    def request(self, text="核对测试值", call="call-1"):
        result = self.box.dispatch("vardnox_task_submit", {"task": text}, call)
        self.assertEqual(result["status"], "pending_approval")
        self.drain()
        self.assertIn(text, self.web.chat_postMessage.call_args.kwargs["text"])
        return result["approval_id"]

    def decide(self, ident, verb="批准", *, owner=None, root="100.1"):
        i = store.ingest(self.home, self.state, owner or self.owner, "thread:" + root,
                         str(time.time_ns()), f"{verb}操作 #{ident}", thread_ts=root)
        return self.db.execute("SELECT response FROM dot_inbox WHERE id=?", (i,)).fetchone()[0]

    def count(self):
        return self.db.execute("SELECT count(*) FROM tasks").fetchone()[0]

    def test_authorised_once_and_only_original_dm_and_thread(self):
        ident = self.request()
        self.assertEqual(self.count(), 0)
        self.decide(ident, root="101.2")
        self.decide(ident, owner=store.owner_key(self.bridge.binding, "D2"))
        self.assertEqual(self.count(), 0)
        self.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (self.ident,))
        self.assertIn("已执行", self.decide(ident))
        self.decide(ident)
        self.assertEqual(self.count(), 1)
        self.drain()
        receipts = [c.kwargs for c in self.web.chat_postMessage.call_args_list if "任务 #1" in c.kwargs["text"]]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["thread_ts"], "100.1")

    def test_reject_expire_tamper_revoke_and_reset_never_mutate(self):
        ident = self.request()
        self.decide(ident, "拒绝")
        self.decide(ident)
        for i, sql in enumerate(("expires=0", """payload='{"task":"替换目标"}'""")):
            self.web.reset_mock()
            key = self.request("测试项"+str(i), "again"+str(i))
            self.db.execute(f"UPDATE dot_approvals SET {sql} WHERE id=?", (key,))
            self.decide(key)
        key = self.request("撤权前", "revocation")
        text = self.path.read_text()
        self.path.write_text(text.replace('permissions=["tasks","schedules"]', 'permissions=[]'))
        self.decide(key)
        self.path.write_text(text)
        self.decide(key)
        key = self.request("重置前", "reset")
        store.ingest(self.home, self.state, self.owner, "main", "reset", "新对话", thread_ts="102.1")
        self.decide(key)
        self.assertEqual(self.count(), 0)

    def test_simulated_confirmation_cannot_authorize_external_paid_or_native_tools(self):
        for name in ("send_email", "pay", "shell", "approve", "vardnox_approve"):
            with self.assertRaises(ValueError):
                self.box.dispatch(name, {"approved": True}, "x")
        ident = self.request()
        with self.assertRaises(ValueError):
            self.box.dispatch("vardnox_task_submit", {"task": "变更目标"}, "call-1")
        self.assertEqual(self.request(call="same-action"), ident)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM dot_approvals").fetchone()[0], 1)
