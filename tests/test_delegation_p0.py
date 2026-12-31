"""P0 acceptance: schema v4, read-only status, service presence and outbox delivery."""
import json
import os
import sqlite3
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from acceptance_support import Instance
from vardnox import slack
from vardnox.core import service_state
from vardnox.core.gateway import cli
from vardnox.core.scheduler import work
from vardnox.core.state import State


V4_TABLES = ("service_status", "deliveries", "delivery_channels", "slack_queries",
             "delivery_alerts", "runtime_notices")


def downgrade_to_v3(f: Instance):
    db = f.state.db
    for table in V4_TABLES:
        db.execute(f"DROP TABLE IF EXISTS {table}")
    db.execute("PRAGMA user_version=3")


class SchemaMigrationTests(unittest.TestCase):
    def test_v3_to_v4_preserves_queue_approval_ledger_and_rejects_duplicates(self):
        from vardnox.core.errors import TaskFailure
        f = Instance(self, "AP")
        f.send("first")
        f.tick(TaskFailure("quota", "limited"))
        f.send("queued later")
        rows = {table: f.rows(f"SELECT * FROM {table} ORDER BY rowid")
                for table in ("tasks", "slack_messages", "approvals", "call_attempts", "policy_days")}
        self.assertEqual(f.rows("SELECT status FROM tasks WHERE id=1"), [("awaiting_approval",)])
        downgrade_to_v3(f)
        f.restart()
        self.assertEqual(f.rows("PRAGMA user_version"), [(7,)])
        for table in V4_TABLES:
            self.assertTrue(f.rows(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)))
        for table, expected in rows.items():
            self.assertEqual(f.rows(f"SELECT * FROM {table} ORDER BY rowid"), expected, table)
        # Old queued task is not executed, approved or re-sent by migration.
        self.assertEqual(f.rows("SELECT status FROM tasks WHERE id=2"), [("queued",)])
        # The outbox unique key is enforced by SQLite itself.
        f.state.db.execute("""INSERT INTO deliveries(task_id,event_id,app_id,team_id,user_id,
            bot_id,channel,thread_ts,category,version,created,updated)
            VALUES (1,NULL,'A1','T1','U1','B1','D1','1.1','receipt',1,1,1)""")
        with self.assertRaises(sqlite3.IntegrityError):
            f.state.db.execute("""INSERT INTO deliveries(task_id,event_id,app_id,team_id,user_id,
                bot_id,channel,thread_ts,category,version,created,updated)
                VALUES (1,NULL,'A1','T1','U1','B1','D1','1.1','receipt',1,1,1)""")

    def test_interrupted_v4_migration_rolls_back_and_future_version_is_refused(self):
        f = Instance(self)
        f.send("queued")
        downgrade_to_v3(f)
        f.state.db.close()
        original = State._migrate_v4

        def interrupted(state):
            original(state)
            raise sqlite3.OperationalError("interrupted")

        with patch.object(State, "_migrate_v4", interrupted), self.assertRaises(sqlite3.OperationalError):
            State(f.home)
        db = sqlite3.connect(f.db_path)
        try:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            for table in V4_TABLES:
                self.assertIsNone(db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())
        finally:
            db.close()
        db = sqlite3.connect(f.db_path)
        db.execute("PRAGMA user_version=99")
        db.commit()
        db.close()
        with self.assertRaisesRegex(RuntimeError, "newer"):
            State(f.home)

    def test_mixed_queue_old_tasks_are_not_executed_or_authorized(self):
        f = Instance(self)
        f.turn("done")
        f.state.enqueue("legacy pending", 0)
        downgrade_to_v3(f)
        f.restart()
        self.assertEqual(f.rows("SELECT status FROM tasks WHERE id=2"), [("queued",)])
        self.assertEqual(f.used, 1)


class StatusQueryTests(unittest.TestCase):
    def test_status_works_with_worker_stopped_no_model_and_budget_exhausted(self):
        for mode in ("stopped", "no_credentials", "budget", "execution_off", "paused"):
            with self.subTest(mode=mode):
                f = Instance(self)
                f.send("secret task text")
                if mode == "no_credentials":
                    del os.environ["VNX_TEST_KEY_A"]
                elif mode == "budget":
                    from vardnox.core.policy import utc_day
                    day = utc_day(f.clock.return_value)
                    f.state.db.execute("INSERT OR REPLACE INTO policy_days(day,used) VALUES (?,10)", (day,))
                elif mode == "execution_off":
                    f.replace("execution_enabled = true", "execution_enabled = false")
                elif mode == "paused":
                    f.state.db.execute("UPDATE policy_state SET pause_reason='consecutive_failures' WHERE id=1")
                before = (f.rows("SELECT * FROM tasks"), f.rows("SELECT * FROM policy_state"),
                          f.rows("SELECT * FROM approvals"))
                used_before = f.used
                f.send("状态")
                f.bridge.deliver_one(f.state, f)
                text = f.posts[-1]["text"]
                for expected in ("入口：", "执行器：", "执行开关：", "等待：", "暂停原因：",
                                 "今日剩余尝试：", "模型候选：", "未确认投递："):
                    self.assertIn(expected, text)
                self.assertNotIn("secret task text", text)
                if mode == "no_credentials":
                    self.assertIn("A 缺少凭据", text)
                if mode == "budget":
                    self.assertIn("今日剩余尝试：0 次", text)
                if mode == "execution_off":
                    self.assertIn("执行开关：已关闭", text)
                if mode == "paused":
                    self.assertIn("连续失败暂停", text)
                self.assertEqual((f.rows("SELECT * FROM tasks"), f.rows("SELECT * FROM policy_state"),
                                  f.rows("SELECT * FROM approvals")), before)
                self.assertEqual(f.used, used_before)
                self.assertEqual(f.calls, [])

    def test_task_status_and_identical_unqueryable_response(self):
        f = Instance(self)
        f.send("first question")
        f.tick()
        f.send("状态 #1")
        f.bridge.deliver_one(f.state, f)
        text = f.posts[-1]["text"]
        for expected in ("任务 #1", "最近变化：", "原因：", "可采取的动作：", "投递状态："):
            self.assertIn(expected, text)
        # CLI task, other DM task, channel task and unknown IDs are indistinguishable.
        f.command("enqueue", "cli task")
        f.send("other dm", channel="D2", event_id="EvD2")
        f.send("状态 #2")
        f.send("状态 #3")
        f.send("状态 #99")
        for _ in range(4):
            f.bridge.deliver_one(f.state, f)
        replies = [p["text"] for p in f.posts if p["text"].startswith("该任务号不可查询")]
        self.assertEqual(len(replies), 3)
        self.assertEqual(set(replies), {"该任务号不可查询。"})
        self.assertNotIn("cli task", str(f.posts))

    def test_command_forms_dedupe_and_ordinary_text(self):
        f = Instance(self)
        f.send("状态 #")
        f.send("状态 #0")
        f.send("状态 #-1")
        f.send("状态 #abc")
        f.send("状态 #9999999999999999999999")
        f.send("状态 #1 extra")
        f.deliver()
        usage = [p["text"] for p in f.posts]
        self.assertEqual(len(usage), 6)
        self.assertTrue(all("用法" in text for text in usage))
        self.assertEqual(f.state.status(None), [])
        f.send("分析网站状态")
        self.assertEqual(f.state.status(1)["task"], "分析网站状态")
        f.send("  状态  ", event_id="EvStatus")
        f.deliver()
        count = len(f.posts)
        f.send("  状态  ", event_id="EvStatus")
        f.deliver()
        self.assertEqual(len(f.posts), count)
        # Channel admin commands are ignored completely.
        f2 = Instance(self)
        f2.send("状态", channel="C1")
        f2.deliver()
        self.assertEqual(f2.posts, [])
        self.assertEqual(f2.state.status(None), [])

    def test_status_query_never_creates_approval_or_changes_branch(self):
        f = Instance(self)
        f.turn("hello")
        branch = f.rows("SELECT * FROM conversation_branches")
        f.send("状态 #1")
        f.deliver()
        self.assertEqual(f.rows("SELECT * FROM conversation_branches"), branch)
        self.assertEqual(f.rows("SELECT * FROM approvals"), [])
        self.assertEqual(f.rows("SELECT count(*) FROM tasks"), [(1,)])
        self.assertEqual(f.rows("SELECT count(*) FROM slack_controls WHERE action='status_query'"), [(1,)])


class ServicePresenceTests(unittest.TestCase):
    def test_heartbeat_boundary_stale_notice_once_and_overdue(self):
        f = Instance(self)
        f.send("waiting task")
        now = f.clock.return_value
        with f.state.write_transaction():
            service_state.record(f.state.db, "worker", "gen-1", now=now, pid=1,
                                 current_task=1, task_deadline=now + 100,
                                 progress="已领取，准备执行")
        # Exactly 15 seconds is not yet stale; more than 15 is.
        with patch("vardnox.core.service_state.time.time", return_value=now + 14.9):
            self.assertEqual(service_state.worker_snapshot(f.state.db, now + 14.9)["status"], "running")
        with patch("vardnox.core.service_state.time.time", return_value=now + 15.1):
            snap = service_state.worker_snapshot(f.state.db, now + 15.1)
            self.assertEqual(snap["status"], "stale")
        f.clock.return_value = now + 16
        f.deliver()
        notices = [p["text"] for p in f.posts if "心跳已过期" in p["text"]]
        self.assertEqual(len(notices), 1)
        f.deliver()
        self.assertEqual(len([p for p in f.posts if "心跳已过期" in p["text"]]), 1)
        f.send("状态")
        f.bridge.deliver_one(f.state, f)
        self.assertIn("心跳已过期", f.posts[-1]["text"])
        # Live heartbeat past the task's own deadline is reported overdue once.
        with f.state.write_transaction():
            service_state.record(f.state.db, "worker", "gen-2", now=now + 20, pid=1,
                                 current_task=1, task_deadline=now + 25)
        f.clock.return_value = now + 30
        with f.state.write_transaction():
            service_state.heartbeat(f.state.db, "worker", "gen-2", now=now + 30)
        snap = service_state.worker_snapshot(f.state.db, now + 30)
        self.assertEqual((snap["status"], snap["overdue"]), ("running", True))
        f.deliver()
        overdue = [p["text"] for p in f.posts if "超过执行截止点" in p["text"]]
        self.assertEqual(len(overdue), 1)
        f.deliver()
        self.assertEqual(len([p for p in f.posts if "超过执行截止点" in p["text"]]), 1)

    def test_worker_records_presence_and_health_cli_is_read_only(self):
        f = Instance(self)
        f.turn("ok")
        row = f.rows("SELECT role,state FROM service_status WHERE role='worker'")
        self.assertEqual(row, [("worker", "stopped")])
        # health works on a legacy database without migrating it.
        downgrade_to_v3(f)
        before = f.db_path.read_bytes()
        out = StringIO()
        with redirect_stdout(out):
            cli(lambda config: f.harness, ["--home", str(f.home), "health"])
        data = json.loads(out.getvalue())
        self.assertIn("worker", data)
        self.assertTrue(data["execution_enabled"])
        self.assertEqual(f.db_path.read_bytes(), before)


class OutboxTests(unittest.TestCase):
    def test_receipt_always_precedes_terminal_even_for_fast_tasks(self):
        f = Instance(self)
        f.send("fast")
        f.tick()
        f.deliver()
        self.assertEqual(len(f.posts), 2)
        self.assertIn("已入队", f.posts[0]["text"])
        self.assertIn("已入队且已结束", f.posts[0]["text"])
        self.assertTrue(f.posts[1]["text"].startswith("Task #1 · succeeded"))
        f.deliver()
        self.assertEqual(len(f.posts), 2)
        # Duplicate event produces no second receipt or task.
        f.send("fast", event_id="Ev1")
        f.deliver()
        self.assertEqual(len(f.posts), 2)

    def test_progress_is_sent_for_slow_tasks_and_never_after_terminal(self):
        f = Instance(self)
        f.send("slow")
        f.deliver()  # receipt
        f.state.claim(f.clock.return_value)
        f.state.db.execute("UPDATE tasks SET started=? WHERE id=1", (f.clock.return_value,))
        with f.state.write_transaction():
            service_state.record(f.state.db, "worker", "g", now=f.clock.return_value, pid=1,
                                 current_task=1, progress="执行中 · 已开始模型调用")
        f.clock.return_value += 6
        f.deliver()
        progress = [p["text"] for p in f.posts if "执行中" in p["text"]]
        self.assertEqual(len(progress), 1)
        f.deliver()
        self.assertEqual(len([p for p in f.posts if "执行中" in p["text"]]), 1)
        f.state.finish(1, "succeeded", result="done")
        f.clock.return_value += 1
        f.deliver()
        self.assertTrue(any(p["text"].startswith("Task #1 · succeeded") for p in f.posts))
        self.assertEqual(f.rows("SELECT state FROM deliveries WHERE category='progress'"),
                         [("sent",)])

    def test_429_holds_terminal_behind_receipt_and_reports_rate_reason(self):
        f = Instance(self)
        f.send("limited")
        f.state.cancel(1)
        limited = RuntimeError("private")
        limited.response = type("R", (), {"status_code": 429, "headers": {"Retry-After": "12"}})()
        with patch.object(f, "chat_postMessage", side_effect=limited):
            self.assertEqual(f.bridge.deliver_one(f.state, f), 12)
        # Terminal is not sent before the receipt, and the channel waits.
        f.bridge.deliver_one(f.state, f)
        self.assertEqual(len(f.posts), 0)
        self.assertEqual(f.rows("SELECT state,reason FROM deliveries WHERE category='receipt'"),
                         [("pending", "rate_limited")])
        f.clock.return_value += 13
        f.deliver()
        texts = [p["text"] for p in f.posts]
        self.assertEqual(len(texts), 2)
        self.assertIn("已入队且已结束", texts[0])
        self.assertTrue(texts[1].startswith("Task #1 · cancelled"))

    def test_permanent_failure_gap_reconcile_once_and_no_recursion(self):
        f = Instance(self)
        f.send("will fail delivery")
        f.state.cancel(1)
        permanent = RuntimeError("private")
        permanent.response = {"ok": False, "error": "channel_not_found"}
        original = f.chat_postMessage
        calls = {"n": 0}

        def first_fails(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise permanent
            return original(**kwargs)

        with patch.object(f, "chat_postMessage", side_effect=first_fails):
            f.deliver()
        self.assertEqual(f.rows("SELECT state,reason FROM deliveries WHERE category='receipt'"),
                         [("failed", "channel_not_found")])
        terminal = [p["text"] for p in f.posts if p["text"].startswith("Task #1 · cancelled")]
        self.assertEqual(len(terminal), 1)
        self.assertIn("回执缺口", terminal[0])
        self.assertEqual(f.rows("SELECT state FROM deliveries WHERE category='terminal'"), [("sent",)])
        # Terminal unconfirmed -> one independent reconciliation prompt.
        f2 = Instance(self)
        f2.send("uncertain terminal")
        f2.state.cancel(1)
        f2.bridge.deliver_one(f2.state, f2)  # receipt sent
        original2 = f2.chat_postMessage
        calls2 = {"n": 0}

        def terminal_times_out(**kwargs):
            calls2["n"] += 1
            if calls2["n"] == 1:
                raise TimeoutError("private")
            return original2(**kwargs)

        with patch.object(f2, "chat_postMessage", side_effect=terminal_times_out):
            f2.deliver()
        self.assertEqual(f2.rows("SELECT state FROM deliveries WHERE category='terminal'"),
                         [("unconfirmed",)])
        prompts = [p["text"] for p in f2.posts if "终态投递未确认" in p["text"]]
        self.assertEqual(len(prompts), 1)
        self.assertIn("状态 #1", prompts[0])
        # A failing prompt is recorded locally and never generates another prompt.
        f3 = Instance(self)
        f3.send("prompt fails")
        f3.state.cancel(1)
        f3.bridge.deliver_one(f3.state, f3)  # receipt sent
        with patch.object(f3, "chat_postMessage", side_effect=TimeoutError("private")):
            f3.deliver()
        before = f3.rows("SELECT count(*) FROM deliveries WHERE category='reconcile'")
        f3.deliver()
        self.assertEqual(f3.rows("SELECT count(*) FROM deliveries WHERE category='reconcile'"), before)
        self.assertTrue(f3.rows("SELECT count(*) FROM delivery_alerts")[0][0] >= 1)

    def test_truncated_and_hidden_channel_answers_do_not_enter_history(self):
        f = Instance(self, channel_results=False)
        long_answer = "A" + "文" * 4200 + "B"
        f.answer = lambda prompt, task: long_answer
        f.send("long question")
        f.tick()
        f.deliver()
        terminal = [p for p in f.posts if p["text"].startswith("Task #1 · succeeded")]
        self.assertEqual(len(terminal), 1)
        self.assertLessEqual(len(terminal[0]["text"]), 4000)
        self.assertIn("Full reply: vardnox status 1", terminal[0]["text"])
        self.assertEqual(len(f.state.status(1)["result"]), len(long_answer))
        f.send("follow up")
        f.tick()
        self.assertNotIn("AAAA", f.prompt)
        self.assertIn("投递状态不确定", f.prompt)
        # A channel answer retained locally is not in history; enabling channel
        # results later must not retroactively expose the old hidden body.
        f2 = Instance(self, channel_results=False)
        f2.answer = lambda prompt, task: "CHANNEL_HIDDEN_MARK"
        root = f2.send("channel question", channel="C1")
        f2.tick()
        f2.deliver()
        self.assertNotIn("CHANNEL_HIDDEN_MARK", str(f2.posts))
        f2.send("channel follow", channel="C1", thread=root)
        f2.tick()
        self.assertNotIn("CHANNEL_HIDDEN_MARK", f2.prompt)
        f2.replace("channel_results = false", "channel_results = true")
        f2.restart()
        f2.send("channel after toggle", channel="C1", thread=root)
        f2.tick()
        self.assertNotIn("CHANNEL_HIDDEN_MARK", f2.prompt)

    def test_old_records_beyond_recent_30_remain_queryable(self):
        f = Instance(self)
        f.send("old question")
        f.tick()
        f.deliver()
        for i in range(35):
            f.state.enqueue(f"newer {i}", 0)
            f.state.db.execute("UPDATE tasks SET status='succeeded', finished=1, result='x' WHERE task=?",
                               (f"newer {i}",))
        f.send("状态 #1")
        f.bridge.deliver_one(f.state, f)
        text = f.posts[-1]["text"]
        self.assertIn("任务 #1", text)
        self.assertIn("投递状态：回执已发送 · 终态已发送", text)


if __name__ == "__main__":
    unittest.main()
