"""R1. Verify prompts at the worker boundary, including legitimate rebindings."""
import re
import secrets
import time
import unittest

from acceptance_support import Instance
from vardnox.core.errors import TaskFailure


class ConversationAcceptance(unittest.TestCase):
    def test_r1_01_three_turns_after_restart(self):
        f = Instance(self)
        code = secrets.token_hex(5)

        def reply(prompt, task):
            if prompt.endswith("他的项目代号是什么？"):
                match = re.search(r"代号是([0-9a-f]+)", prompt)
                return match[1] if match and "负责人是小林" in prompt else "unknown"
            return "收到"

        f.answer = reply
        f.turn("项目代号是" + code)
        f.turn("它的负责人是小林")
        f.restart()
        f.turn("他的项目代号是什么？")
        self.assertEqual(f.prompt.count(code), 1)
        self.assertIn(code, f.final(3)[0]["text"])
        self.assertEqual(f.used, 3)

    def test_r1_02_root_cutoff_and_exact_branch_order(self):
        f = Instance(self)
        m1 = f.turn("MARK_1")
        m2 = f.turn("MARK_2")
        for n, thread, expected in [(3, m1, "13"), (4, m2, "124"), (5, m1, "135"),
                                    (6, m2, "1246"), (7, None, "127")]:
            f.turn(f"MARK_{n}", thread=thread)
            self.assertEqual(re.findall(r"MARK_(\d)", f.prompt), list(expected))

    def test_r1_03_reset_replay_and_memory(self):
        f = Instance(self)
        memory = f.home / "memory/MEMORY.md"
        before = memory.read_bytes()
        f.turn("OLD_MAIN")
        f.send("新对话", event_id="EvReset")
        f.deliver()
        f.restart()
        f.turn("NEW_MAIN")
        f.send("新对话", event_id="EvReset")
        f.turn("next")
        self.assertNotIn("OLD_MAIN", f.prompt)
        self.assertIn("NEW_MAIN", f.prompt)
        self.assertEqual(memory.read_bytes(), before)
        self.assertEqual(f.state.status(1)["task"], "OLD_MAIN")
        # Each accepted message has an independent receipt plus its reply;
        # reset commands only send their control reply.
        self.assertEqual((len(f.posts), f.used), (7, 3))

    def test_r1_04_thread_reset(self):
        for channel, prior in [("D1", True), ("D1", False), ("C1", True)]:
            with self.subTest(channel=channel, prior=prior):
                f = Instance(self)
                root = f.turn("ROOT_MARK", channel=channel)
                if prior:
                    f.turn("OLD_THREAD", thread=root, channel=channel)
                    self.assertIn("ROOT_MARK", f.prompt)
                used = f.used
                f.send("新对话", thread=root, channel=channel)
                f.deliver()
                f.restart()
                self.assertEqual(f.used, used)
                f.turn("fresh", thread=root, channel=channel)
                fresh = f.prompt
                if channel == "D1":
                    f.turn("main")
                    self.assertIn("ROOT_MARK", f.prompt)
                    self.assertNotIn("OLD_THREAD", f.prompt)
                self.assertNotIn("OLD_THREAD", fresh)
                self.assertNotIn("ROOT_MARK", fresh)

    def test_r1_05_status_only_cannot_introduce_hidden_answer(self):
        f = Instance(self, channel_results=False)
        f.answer = lambda prompt, task: "LOCAL_ONLY"
        root = f.turn("channel question", channel="C1")
        self.assertNotIn("LOCAL_ONLY", f.posts[0]["text"])
        f.turn("channel follow-up", channel="C1", thread=root)
        self.assertNotIn("LOCAL_ONLY", f.prompt)

    def test_r1_06_r1_07_change_one_binding_at_a_time(self):
        for change in ("none", "app", "app_bot", "user", "team", "channel", "home", "dm_app"):
            with self.subTest(change=change):
                f = Instance(self)
                route = {} if change == "dm_app" else dict(channel="C1", thread="99.000")
                f.answer = lambda prompt, task: "ANSWER_MARK"
                f.turn("QUESTION_MARK", **route)
                self.assertIn("ANSWER_MARK", f.final(1)[0]["text"])
                if change in ("app", "app_bot", "dm_app"):
                    f.replace('app_id = "A1"', 'app_id = "A2"')
                elif change == "user":
                    f.replace('user_id = "U1"', 'user_id = "U2"')
                elif change == "team":
                    f.replace('team_id = "T1"', 'team_id = "T2"')
                elif change == "channel":
                    route["channel"] = "C2"
                elif change == "home":
                    f = Instance(self)
                f.restart(bot="B2" if change == "app_bot" else "B1")
                f.turn("NEW_REQUEST", **route)
                self.assertIn("NEW_REQUEST", f.prompt)
                self.assertEqual(f.posts[-1]["channel"], route.get("channel", "D1"))
                self.assertEqual([f.prompt.count(x) for x in ("QUESTION_MARK", "ANSWER_MARK")],
                                 [1, 1] if change == "none" else [0, 0])

    def test_r1_09_r1_10_delivery_gap(self):
        for status in ("pending", "waiting", "sending", "unconfirmed", "sent"):
            with self.subTest(status=status):
                f = Instance(self)
                f.send("PREVIOUS")
                f.tick("PREVIOUS_ANSWER")
                if status == "sent":
                    f.deliver()
                else:
                    f.state.db.execute("UPDATE slack_messages SET delivery=?", (status,))
                f.send("next")
                f.tick()
                self.assertEqual("PREVIOUS_ANSWER" in f.prompt, status == "sent")
                self.assertEqual("上下文可能不完整" in f.prompt, status != "sent")

    def test_r1_11_turn_limit(self):
        for turns in (11, 12, 13):
            with self.subTest(turns=turns):
                f = Instance(self, budget=20)
                for i in range(turns):
                    f.turn(f"MARK_{i}")
                f.turn("next")
                self.assertEqual(re.findall(r"MARK_(\d+)", f.prompt),
                                 [str(i) for i in range(turns)][-12:])
                self.assertEqual("省略" in f.prompt, turns > 12)

    def test_r1_12_whole_turn_char_limit(self):
        # Known external prompt format, with a fixed one-digit task id and reply.
        overhead = len("[第 1 轮]\n用户：\n助手：OK")
        for length in (499, 500, 501, 700 + overhead, 8000, 8001):
            with self.subTest(length=length):
                limit = 500 if length < 8000 else 8000
                f = Instance(self, limits="[conversation]\nmax_chars=500" if limit == 500 else "")
                body = "测\n" + "文" * (length - overhead - 2)
                f.turn(body)
                f.turn("next")
                if length <= limit:
                    self.assertIn(body, f.prompt)
                    self.assertNotIn("省略", f.prompt)
                else:
                    self.assertEqual(f.prompt.count("文文"), 0)
                    self.assertIn("省略", f.prompt)

    def test_r1_15_delivery_between_attempts(self):
        f = Instance(self, "AB")
        f.turn("FIRST_MARK")
        f.send("SECOND_MARK")
        f.tick()
        f.send("THIRD_MARK")

        def rate_after_delivery():
            f.bridge.deliver_one(f.state, f)
            return TaskFailure("rate_limit", "limited")

        f.tick(rate_after_delivery)
        self.assertEqual(f.aliases, ["A", "A", "A", "B"])
        self.assertEqual(f.calls[-2][1], f.prompt)
        self.assertIn("FIRST_MARK", f.prompt)
        self.assertIn("上下文可能不完整", f.prompt)
        self.assertNotIn("SECOND_MARK", f.prompt)
        f.deliver()
        f.turn("fourth")
        for marker in ("FIRST_MARK", "SECOND_MARK", "THIRD_MARK"):
            self.assertEqual(f.prompt.count(marker), 1)

    def test_r1_09_mixed_terminal_states(self):
        f = Instance(self)
        f.turn("VISIBLE")
        f.send("FAILED_MARK")
        with self.assertRaisesRegex(TaskFailure, "auth"):
            f.tick(TaskFailure("auth", "failed"))
        f.deliver()
        f.send("CANCEL_MARK")
        f.state.cancel(3)
        f.deliver()
        f.send("INTERRUPTED_MARK")
        f.state.db.execute("UPDATE tasks SET status='running' WHERE id=4")
        f.restart()
        f.tick()
        f.deliver()
        f.command("enqueue", "INTERNAL_MARK")
        f.tick()
        f.turn("LAST_VISIBLE")
        f.turn("follow")
        self.assertEqual(re.findall(r"用户：([^\n]+)", f.prompt), ["VISIBLE", "LAST_VISIBLE"])

    def test_r1_10_recheck_after_confirmation(self):
        for status in ("pending", "waiting", "sending", "unconfirmed"):
            with self.subTest(status=status):
                f = Instance(self)
                for i in range(1, 4):
                    f.send(f"MARK_{i}")
                f.tick("ONE")
                if status in ("sending", "unconfirmed"):
                    # The terminal delivery for task 1 is stuck; it is never
                    # confirmed and therefore cannot enter later history.
                    f.bridge._ensure_terminal(f.state, time.time())
                    f.state.db.execute(
                        "UPDATE deliveries SET state=? WHERE task_id=1 AND category='terminal'",
                        (status,))
                    f.state.db.execute(
                        "UPDATE slack_messages SET delivery=? WHERE task_id=1", (status,))
                f.tick("TWO")
                self.assertNotIn("ONE", f.prompt)
                self.assertNotIn("MARK_3", f.prompt)
                self.assertIn("上下文可能不完整", f.prompt)
                f.restart()
                f.deliver()
                f.tick()
                confirmed = status in ("pending", "waiting")
                self.assertEqual("ONE" in f.prompt, confirmed)
                self.assertIn("TWO", f.prompt)
                self.assertEqual("上下文可能不完整" in f.prompt, not confirmed)
                self.assertEqual(len(f.final(1)), int(confirmed))

    def test_r1_11_contiguous_suffix(self):
        for turns in (1, 12):
            with self.subTest(turns=turns):
                f = Instance(self, limits=f"[conversation]\nmax_turns={turns}\nmax_chars=500")
                for text in ("EARLY", "BLOCK" * 105, "THIRD", "FOURTH", "NEXT"):
                    f.turn(text)
                expected = ["FOURTH"] if turns == 1 else ["THIRD", "FOURTH"]
                self.assertEqual(re.findall(r"用户：([^\n]+)", f.prompt), expected)
                self.assertIn(f"{4 - len(expected)} 轮对话已省略", f.prompt)

