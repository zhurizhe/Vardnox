"""Approval and conversation ordering through the real Slack bridge."""
import importlib.util
import io
import os
import sqlite3
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from acceptance_support import Instance
from vardnox.core.errors import TaskFailure

sdk = unittest.skipUnless(importlib.util.find_spec("slack_sdk"), "install the Slack extra")


class Approvals(unittest.TestCase):
    @sdk
    def test_r1_05_r1_08_non_target_events(self):
        f = Instance(self, sdk=True)
        f.turn("KEEP")
        for change in (dict(user="U2"), dict(envelope={"api_app_id": "A2"}),
                       dict(envelope={"team_id": "T2"}), dict(bot_id="B1"),
                       dict(edited={"ts": "1.0"}), dict(subtype="message_deleted"),
                       dict(files=[{"id": "F"}]), dict(channel_type="mpim"),
                       dict(channel="C1", mention=False), dict(channel="C3"),
                       dict(channel="C1", envelope={"is_ext_shared_channel": True})):
            f.send("新对话", **change)
        f.turn("next")
        self.assertIn("KEEP", f.prompt)
        self.assertEqual((len(f.posts), len(f.state.status(None)), f.used), (4, 2, 2))
        self.assertEqual(len(f.final(1)), 1)
        self.assertEqual(len(f.final(2)), 1)
        self.assertEqual(f.rows("SELECT task_id,state FROM deliveries WHERE category='receipt' ORDER BY task_id"),
                         [(1, "sent"), (2, "sent")])
        root = f.turn("CHANNEL_ONLY", channel="C1")
        f.turn("same", channel="C1", thread=root)
        self.assertIn("CHANNEL_ONLY", f.prompt)
        self.assertEqual(f.posts[-1]["thread_ts"], root)
        f.send("held", channel="C1")
        f.tick("DO_NOT_DELIVER")
        f.replace('["C1", "C2"]', '["C2"]')
        f.restart()
        f.deliver(2)
        f.turn("DM")
        self.assertNotIn("CHANNEL_ONLY", f.prompt)
        self.assertNotIn("DO_NOT_DELIVER", str(f.posts))
        self.assertEqual(f.posts[-1]["channel"], "D1")

    def test_r1_14_branch_release(self):
        for decision in ("允许", "拒绝", "cancel", "silent"):
            with self.subTest(decision=decision):
                f = Instance(self, "AP")
                thread = f.wait_for_approval()
                f.send("second")
                f.send("third")
                f.command("models", "reset", "A")
                f.send("sibling", thread="99.001")
                f.tick()
                f.tick()
                self.assertEqual(f.aliases, ["A", "A"])
                self.assertTrue(f.prompt.endswith("sibling"))
                f.restart()
                if decision == "silent":
                    f.clock.return_value += 700
                elif decision == "cancel":
                    f.state.cancel(1)
                else:
                    f.send(decision + " #1", thread=thread)
                f.restart()
                for _ in range(4):
                    f.tick()
                    f.deliver(10)
                actual = [c[1].split("## Task\n")[-1] for c in f.calls[2:]]
                self.assertEqual(actual, (["first"] if decision == "允许" else []) + ["second", "third"])
                self.assertIn("second", f.prompt)
                self.assertEqual("first" in f.prompt, decision == "允许")

    def test_r4_01_approval_disclosure(self):
        for cause in ("quota", "missing", "class", "cooling", "web"):
            with self.subTest(cause=cause):
                f = Instance(self, "AP", web=True, options={"P": {"fee_info": "fee=1"}})
                f.turn("private_mark")
                if cause == "missing":
                    del os.environ["VNX_TEST_KEY_A"]
                if cause == "class":
                    f.replace('alias = "A"', 'alias = "A"\ndata_classes = ["public"]')
                if cause == "cooling":
                    f.state.policy.set_cooldown("providerA:VNX_TEST_KEY_A",
                                                f.clock.return_value + 60, "rate_limit", f.clock.return_value)
                f.send("请搜索 X" if cause == "web" else "ask")
                f.tick(TaskFailure("quota", "empty"))
                f.deliver()
                self.assertEqual(f.state.status(2)["status"], "awaiting_approval")
                self.assertNotIn("P", f.aliases)
                text = f.posts[-1]["text"]
                for part in ("model-P", "fee=1", "允许 #2", "拒绝 #2", "10 分钟"):
                    self.assertIn(part, text)
                self.assertNotIn("private_mark", text)
                if cause in ("missing", "class", "cooling"):
                    self.assertNotEqual(f.state.status(2)["approval"]["reason"], "quota")
                elif cause == "quota":
                    self.assertRegex(text, "历史|对话|前文")
                else:
                    self.assertIn("网页", text)

    @sdk
    def test_r4_02_wrong_decision_origin(self):
        for change in (dict(user="U2"), dict(envelope={"api_app_id": "A2"}),
                       dict(envelope={"team_id": "T2"}), dict(bot_id="B1"),
                       dict(channel="D2"), dict(thread="99.99"), dict(thread=None),
                       dict(text="允许 #2"), dict(text="> 允许 #1"), dict(text="允许 #1 并继续"),
                       dict(channel="C1")):
            with self.subTest(change=change):
                f = Instance(self, "APQ", sdk=True)
                thread = f.wait_for_approval()
                f.send(**(dict(text="允许 #1", thread=thread) | change))
                self.assertEqual(f.state.status(1)["approval"]["status"], "pending")
                self.assertEqual(f.used, 1)
                f.send("允许 #1", thread=thread)
                # A quoted mention can enqueue an unrelated task in another branch.
                f.command("models", "reset")
                for _ in range(2):
                    f.tick()
                self.assertEqual((f.aliases.count("P"), f.aliases.count("Q")), (1, 0))
                self.assertEqual(f.state.status(1)["approval"]["status"], "consumed")

    @sdk
    def test_r4_03_sdk_channel_approval(self):
        f = Instance(self, "AP", sdk=True, channel_results=False)
        thread = f.wait_for_approval("C1")
        prompts = [p for p in f.posts if "允许 #1" in p["text"]]
        self.assertEqual(len(prompts), 1)
        self.assertEqual(prompts[0]["channel"], "U1")
        self.assertEqual(f.posts[0]["channel"], "C1")
        self.assertIn("已入队", f.posts[0]["text"])
        f.send("允许 #1", channel="D9", thread="99.0")
        f.tick()
        self.assertEqual(f.aliases, ["A"])
        f.send("允许 #1", channel="D9", thread=thread)
        f.tick("SECRET_BODY")
        f.deliver(2)
        self.assertEqual(f.rows("SELECT message_channel,message_ts FROM approvals"), [("D9", thread)])
        self.assertEqual(f.aliases, ["A", "P"])
        self.assertEqual(f.final(1)[0]["channel"], "C1")
        self.assertNotIn("SECRET_BODY", str(f.posts))

    def test_r4_04_first_decision_wins(self):
        for first, other in (("允许", "拒绝"), ("拒绝", "允许")):
            with self.subTest(first=first):
                f = Instance(self, "APQ")
                thread = f.wait_for_approval()
                for text, event in [(first, "EvX"), (other, "EvY"), (first, "EvX"), (first, "EvZ")]:
                    f.send(text + " #1", thread=thread, event_id=event)
                    f.restart()
                f.tick()
                f.send("允许 #1", thread=thread, event_id="EvX")
                f.send("another")
                f.tick()
                self.assertEqual(f.aliases, list("AP" if first == "允许" else "A"))
                self.assertEqual(f.state.status(2)["status"], "awaiting_approval")
                self.assertEqual(f.rows("SELECT count(*) FROM slack_controls WHERE event_id='EvX'"), [(1,)])

    def test_r4_05_waiting_cannot_consume_final(self):
        for receipt in (False, True):
            for decision in ("允许", "拒绝", "expiry"):
                with self.subTest(receipt=receipt, decision=decision):
                    f = Instance(self, "AP")
                    f.send("first")
                    if receipt:
                        f.deliver()
                    f.tick(TaskFailure("quota", "empty"))
                    f.deliver(3)
                    # The receipt is always sent before the approval prompt.
                    thread = "200.000002"
                    if decision == "expiry":
                        f.clock.return_value += 601
                    f.send(("允许" if decision == "expiry" else decision) + " #1", thread=thread)
                    f.restart()
                    f.tick("CONFIRMED")
                    f.deliver(3)
                    expected = "succeeded" if decision == "允许" else "cancelled"
                    self.assertEqual(f.state.status(1)["status"], expected)
                    self.assertEqual(len(f.final(1, expected)), 1, [p["text"].splitlines()[0] for p in f.posts])
                    f.command("models", "reset")
                    f.turn("after")
                    self.assertEqual("CONFIRMED" in f.prompt, decision == "允许")

    def test_r4_06_approval_binding(self):
        for case in ("model", "alias", "credential", "class", "fee", "disabled", "permission",
                     "endpoint", "legacy", "cancel"):
            with self.subTest(case=case):
                f = Instance(self, "APQ")
                thread = f.wait_for_approval()
                f.send("允许 #1", thread=thread)
                if case == "legacy":
                    f.config.write_text(f.config.read_text().split("[[models")[0])
                elif case == "cancel":
                    f.state.cancel(1)
                else:
                    changes = {"model": ("model-P", "model-new"), "alias": ('alias = "P"', 'alias = "R"'),
                               "credential": ("VNX_TEST_KEY_P", "VNX_TEST_KEY_Q"),
                               "endpoint": ('[providers.providerP]\nbase_url = "http://127.0.0.1:1/v1"',
                                            '[providers.providerP]\nbase_url = "http://127.0.0.1:2/v1"'),
                               "permission": ('"VNX_TEST_KEY_P"\npermission = "paid"',
                                              '"VNX_TEST_KEY_P"\npermission = "auto"')}
                    extra = {"class": 'data_classes = ["personal"]', "fee": 'fee_info="new"',
                             "disabled": "enabled=false"}
                    if case in extra:
                        f.replace('alias = "P"', 'alias = "P"\n' + extra[case])
                    else:
                        f.replace(*changes[case])
                try:
                    f.tick()
                except TaskFailure as exc:
                    self.fail(f"expected cancellation before launch, got {exc.code}, calls={f.aliases}")
                self.assertEqual((f.aliases, f.used), (["A"], 1))
                self.assertEqual(f.state.status(1)["status"], "cancelled")
                if case != "cancel":
                    self.assertEqual(f.state.status(1)["error_code"], "approval_config_changed")

    def test_r4_07_block_until_expired(self):
        for gate in ("budget", "paused", "disabled"):
            with self.subTest(gate=gate):
                f = Instance(self, "AP", budget=2)
                thread = f.wait_for_approval()
                if gate == "budget":
                    f.command("models", "reset")
                    f.turn("sibling", thread="99.000")
                elif gate == "disabled":
                    f.replace("execution_enabled = true", "execution_enabled = false")
                else:
                    f.state.db.execute("UPDATE policy_state SET pause_reason='consecutive_failures'")
                f.send("允许 #1", thread=thread)
                if gate == "disabled":
                    with self.assertRaisesRegex(ValueError, "disabled"):
                        f.tick()
                    f.replace("execution_enabled = false", "execution_enabled = true")
                else:
                    f.tick()
                self.assertNotIn("P", f.aliases)
                f.clock.return_value += 86400
                f.command("policy", "resume")
                f.tick()
                self.assertNotIn("P", f.aliases)
                self.assertEqual(f.state.status(1)["error_code"], "approval_expired")

    def test_r4_08_expiry_boundary(self):
        for offset in (-1, 0, 1, "late_claim", "silent"):
            with self.subTest(offset=offset):
                f = Instance(self, "AP")
                thread = f.wait_for_approval()
                end = f.state.status(1)["approval"]["expires_at"]
                if offset != "silent":
                    f.clock.return_value = end + (-1 if offset == "late_claim" else offset) - .01
                    f.send("允许 #1", thread=thread)
                if offset in ("silent", "late_claim"):
                    f.clock.return_value = end + 100
                f.tick()
                self.assertEqual(f.aliases, list("AP" if offset == -1 else "A"))
                if offset != -1:
                    self.assertEqual(f.state.status(1)["error_code"], "approval_expired")

    def test_r4_09_atomic_charge_and_interruption(self):
        for point in ("rollback", "before_launch", "after_launch"):
            with self.subTest(point=point):
                f = Instance(self, "AP")
                thread = f.wait_for_approval()
                f.send("允许 #1", thread=thread)
                if point == "rollback":
                    f.state.db.execute("""CREATE TRIGGER stop BEFORE UPDATE OF status ON approvals
                        WHEN NEW.status='consumed' BEGIN SELECT RAISE(ABORT,'injected'); END""")
                    with self.assertRaisesRegex(sqlite3.IntegrityError, "injected"):
                        f.tick()
                    self.assertEqual(f.rows("SELECT status FROM approvals"), [("approved",)])
                    self.assertEqual((f.used, f.aliases), (1, ["A"]))
                else:
                    def stop(*args, **kwargs):
                        raise SystemExit
                    if point == "before_launch":
                        f.harness.run.side_effect = stop
                    else:
                        f.answer = stop
                    with self.assertRaises(SystemExit):
                        f.tick()
                    f.harness.run.side_effect = f.invoke
                    for _ in range(2):
                        f.restart()
                        f.tick()
                    self.assertEqual(f.rows("SELECT status FROM approvals"), [("consumed",)])
                    self.assertEqual((f.used, f.aliases.count("P")), (2, int(point == "after_launch")))
                    self.assertEqual(f.state.status(1)["status"], "interrupted")

    @sdk
    def test_r4_10_approval_send_uncertainty(self):
        for case in ("ack_lost", "no_ts", "crash"):
            with self.subTest(case=case):
                f = Instance(self, "AP", sdk=True)
                f.send("first")
                f.tick(TaskFailure("quota", "empty"))
                def accepted(**kwargs):
                    f.posts.append(kwargs)
                    if case == "crash":
                        raise SystemExit
                    if case == "ack_lost":
                        raise TimeoutError
                    return {"ok": True, "channel": "D1"}
                with patch.object(f, "chat_postMessage", accepted), redirect_stderr(io.StringIO()):
                    if case == "crash":
                        with self.assertRaises(SystemExit):
                            f.deliver()
                    else:
                        f.deliver()
                f.restart()
                f.clock.return_value += 6
                f.deliver(2)
                f.send("允许 #1", thread="299.000099")
                f.tick()
                self.assertEqual(f.aliases, ["A"])
                self.assertEqual(sum("允许 #1" in p["text"] for p in f.posts), 1)
                self.assertTrue(f.rows("SELECT action FROM slack_controls WHERE task_id=1 AND action!='ignored'"))

    def test_r4_11_local_and_slack_authority(self):
        for decision in ("approve", "reject", "expired", "slack"):
            with self.subTest(decision=decision):
                f = Instance(self, "AP")
                if decision == "slack":
                    f.wait_for_approval()
                    with self.assertRaises(ValueError):
                        f.command("approval", "approve", "1")
                else:
                    f.command("enqueue", "local")
                    f.tick(TaskFailure("quota", "empty"))
                    f.deliver()
                    self.assertFalse(f.posts)
                    self.assertIn("pending", f.command("approval", "list"))
                    if decision == "expired":
                        f.clock.return_value += 600
                    f.command("approval", "reject" if decision == "reject" else "approve", "1")
                    with self.assertRaises(ValueError):
                        f.command("approval", "approve", "1")
                f.tick()
                self.assertEqual(f.aliases, list("AP" if decision == "approve" else "A"))
                if decision in ("expired", "reject"):
                    self.assertEqual(f.state.status(1)["error_code"],
                                     "approval_expired" if decision == "expired" else "approval_denied")

    def test_r4_12_paid_not_offered_twice(self):
        for reason in ("rate_limit", "quota", "network"):
            with self.subTest(reason=reason):
                f = Instance(self, "APQ")
                thread = f.wait_for_approval()
                f.send("允许 #1", thread=thread)
                f.command("models", "reset", "A")
                try:
                    f.tick(TaskFailure(reason, "paid failure"))
                except TaskFailure as exc:
                    self.assertIn(exc.code, (reason, "all_unavailable"))
                f.restart()
                f.tick()
                self.assertEqual(f.aliases, ["A", "P"])
                self.assertEqual(f.rows("SELECT status FROM approvals WHERE candidate_alias='P'"), [("consumed",)])

    @sdk
    def test_r4_13_final_delivery(self):
        from slack_sdk.errors import SlackApiError
        from slack_sdk.web.slack_response import SlackResponse
        for case in ("429", "lost", "crash"):
            with self.subTest(case=case):
                f = Instance(self, "AB", sdk=True)
                f.send("first")
                f.tick("FINAL_MARK")
                f.bridge.deliver_one(f.state, f)  # receipt must not consume the terminal fault
                self.assertEqual(f.rows("SELECT state FROM deliveries WHERE category='receipt'"), [("sent",)])
                def send(**message):
                    if case == "429":
                        response = SlackResponse(client=None, http_verb="POST", api_url="mock", req_args={},
                                                 data={"ok": False}, headers={"Retry-After": "9"}, status_code=429)
                        raise SlackApiError("limited", response)
                    f.posts.append(message)
                    if case == "lost":
                        raise TimeoutError
                    raise SystemExit
                with patch.object(f, "chat_postMessage", send), redirect_stderr(io.StringIO()):
                    if case == "crash":
                        with self.assertRaises(SystemExit):
                            f.deliver()
                    else:
                        delay = f.bridge.deliver_one(f.state, f)
                        if case == "429":
                            self.assertEqual(delay, 9)
                            f.clock.return_value += delay
                f.restart()
                f.deliver(2)
                self.assertEqual((len(f.final(1)), f.aliases, f.used), (1, ["A"], 1))
                f.turn("next")
                self.assertEqual("FINAL_MARK" in f.prompt, case == "429")
                self.assertEqual("上下文可能不完整" in f.prompt, case != "429")

