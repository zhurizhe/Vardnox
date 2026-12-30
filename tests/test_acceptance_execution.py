"""Acceptance at the CLI, SQLite commit, model entry and recovery boundaries."""
import io
import json
import os
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from unittest.mock import patch

from acceptance_support import Instance
from vardnox.core.errors import TaskFailure
from vardnox.core.models import ModelConfigError
from vardnox.core.state import State
from vardnox.core import supervisor


def limited(code="rate_limit", delay=None):
    return TaskFailure(code, "provider rejected", retry_after=delay)


class Gates(unittest.TestCase):
    def test_g_01_execution_and_entry_gates(self):
        f = Instance(self)
        f.send("hello")
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as err:
            f.command("work", "--once")
        self.assertEqual(err.exception.code, 2)
        f.replace("execution_enabled = true", "execution_enabled = false")
        with self.assertRaisesRegex(ValueError, "disabled"):
            f.command("work", "--once", "--execute")
        self.assertEqual((f.calls, f.used), ([], 0))
        f.replace("execution_enabled = false", "execution_enabled = true")
        f.command("work", "--once", "--execute")
        f.tick()
        self.assertEqual((f.aliases, f.used), (["A"], 1))
        f.replace("[slack]\nenabled = true", "[slack]\nenabled = false")
        with redirect_stderr(io.StringIO()):
            f.send("unbound", expect_ack=False)
        self.assertEqual(f.rows("SELECT count(*) FROM tasks"), [(1,)])

    def test_g_02_g_03_migration_rollback_reopen_and_reconcile(self):
        f = Instance(self, web=True)
        f.turn("done")
        f.send("undelivered")
        f.tick()
        f.state.db.execute("UPDATE slack_messages SET delivery='unconfirmed' WHERE task_id=2")
        f.bridge._ensure_terminal(f.state, f.clock.return_value)
        f.state.db.execute("UPDATE deliveries SET state='unconfirmed' WHERE task_id=2")
        f.send("queued")
        db = f.state.db
        db.executescript("""
            DROP INDEX attempts_task;
            CREATE TABLE old(task_id INTEGER PRIMARY KEY,day TEXT,charged_at REAL);
            INSERT INTO old SELECT task_id,day,charged_at FROM call_attempts;
            DROP TABLE call_attempts;
            ALTER TABLE old RENAME TO call_attempts;
            PRAGMA user_version=2;
        """)
        def snapshot():
            return [f.rows("SELECT * FROM " + table + " ORDER BY rowid")
                    for table in ("tasks", "slack_messages", "policy_days", "browser_tasks")]
        before = snapshot()
        old = f.rows("SELECT * FROM call_attempts ORDER BY task_id")
        migrate = State._migrate_v3

        def interrupt(state):
            migrate(state)
            raise sqlite3.OperationalError("interrupted migration")

        with patch.object(State, "_migrate_v3", interrupt), self.assertRaisesRegex(
                sqlite3.OperationalError, "interrupted migration"):
            State(f.home)
        self.assertEqual(f.rows("PRAGMA user_version"), [(2,)])
        self.assertEqual(f.rows("SELECT * FROM call_attempts ORDER BY task_id"), old)
        for _ in range(2):
            f.restart()
            self.assertEqual(f.rows("PRAGMA user_version"), [(6,)])
            self.assertEqual(f.rows("PRAGMA integrity_check"), [("ok",)])
            self.assertEqual(snapshot(), before)
            self.assertEqual(f.rows("SELECT task_id,day,charged_at,outcome FROM call_attempts ORDER BY id"),
                             [(*r, "legacy") for r in old])
        f.tick()
        f.deliver(6)
        self.assertEqual((len(f.final(2)), len(f.final(3)), f.used), (0, 1, 3))

    def test_g_03_read_only_and_concurrent_initialization(self):
        for entry in ("status", "slack", "race"):
            with self.subTest(entry=entry):
                f = Instance(self)
                f.turn("done")
                f.state.db.execute("PRAGMA user_version=2")
                before = f.db_path.read_bytes()
                if entry == "race":
                    ready = threading.Barrier(2)
                    def open_db(bridge):
                        from vardnox import slack
                        ready.wait(timeout=10)
                        db = State(f.home)
                        try:
                            if bridge:
                                slack._prepare(db)
                            return db.status(1)["result"]
                        finally:
                            db.db.close()
                    with ThreadPoolExecutor(2) as pool:
                        self.assertEqual(list(pool.map(open_db, [True, False])), ["OK", "OK"])
                    self.assertEqual(f.rows("PRAGMA user_version"), [(6,)])
                    self.assertEqual(f.rows("PRAGMA integrity_check"), [("ok",)])
                    self.assertEqual(f.used, 1)
                else:
                    f.command(*(("slack", "status") if entry == "slack" else ("status", "1")))
                    self.assertEqual(f.rows("PRAGMA user_version"), [(2,)])
                    self.assertTrue(before == f.db_path.read_bytes())

    def test_g_04_synthetic_secrets(self):
        for error in (None, "auth", "rate_limit", "quota", "browser_no_read"):
            with self.subTest(error=error):
                f = Instance(self, "AP", web=True)
                tokens = dict(VARDNOX_SLACK_APP_TOKEN="dummy-app-token",
                              VARDNOX_SLACK_BOT_TOKEN="dummy-bot-token")
                with patch.dict(os.environ, tokens):
                    f.send("请搜索 X" if error == "browser_no_read" else "private")
                    if error:
                        f.responses.append(TaskFailure(error, "mock failure"))
                    log = io.StringIO()
                    with redirect_stderr(log):
                        try:
                            out = f.command("work", "--once", "--execute")
                        except TaskFailure as exc:
                            self.assertEqual(exc.code, error)
                            out = str(exc)
                        f.deliver(2)
                    self.assertFalse(set(tokens).intersection(os.environ))
                    self.assertEqual(f.aliases, ["A"])
                    outputs = (out + log.getvalue() + str(f.posts) + f.command("models", "check")
                               + f.command("status", "1") + "\n".join(f.state.db.iterdump()))
                    self.assertFalse(any(value in outputs for value in
                                         [*tokens.values(), "synthetic-value-A", "synthetic-value-P"]))

    def test_g_05_rollback_lost_ack_replay(self):
        f = Instance(self)
        f.state.db.execute("""CREATE TRIGGER stop BEFORE INSERT ON slack_messages
                           BEGIN SELECT RAISE(ABORT,'injected'); END""")
        with redirect_stderr(io.StringIO()):
            f.send("ONCE", event_id="EvX", expect_ack=False)
            self.assertEqual(f.rows("SELECT count(*) FROM tasks"), [(0,)])
            f.state.db.execute("DROP TRIGGER stop")
            committed = []

            def lost_ack(*args):
                committed.append(f.rows("SELECT id FROM tasks JOIN slack_messages ON id=task_id"))
                raise TimeoutError()

            f.socket.send_socket_mode_response.side_effect = lost_ack
            f.send("ONCE", event_id="EvX")
            f.socket.send_socket_mode_response.side_effect = None
        self.assertEqual(committed, [[(1,)]])
        f.restart()
        f.send("ONCE", event_id="EvX")
        f.tick()
        f.deliver(2)
        f.turn("next")
        self.assertEqual((len(f.final(1)), f.used, f.prompt.count("ONCE")), (1, 2, 1))


class CandidateTests(unittest.TestCase):
    def test_r2_01_invalid_at_every_entry(self):
        for field, value in [("alias", "A"), ("provider", "absent"), ("credential", "not-env"),
                             ("permission", "free"), ("data_classes", ["private"]),
                             ("base_url", "broken"), ("candidates", [])]:
            with self.subTest(field=field):
                f = Instance(self, "AB", options={"B": {field: value}} if field not in
                             ("base_url", "candidates") else {})
                if field == "base_url":
                    f.replace("[providers.providerB]\nbase_url = \"http://127.0.0.1:1/v1\"",
                              '[providers.providerB]\nbase_url = "broken"')
                if field == "candidates":
                    f.config.write_text(f.config.read_text().split("[[models")[0] + "[models]\ncandidates=[]")
                f.send("probe")
                for command in (("check",), ("models", "check"), ("work", "--once", "--execute")):
                    with self.assertRaises(ModelConfigError) as exc:
                        f.command(*command)
                    self.assertNotIn("synthetic-value", str(exc.exception))
                self.assertEqual((f.used, f.calls), (0, []))

    def test_r2_02_missing_and_disabled(self):
        f = Instance(self, "ABC", options={"C": {"enabled": False}})
        del os.environ["VNX_TEST_KEY_A"]
        report = json.loads(f.command("models", "check"))
        self.assertEqual([r["status"] for r in report["candidates"]],
                         ["missing_credential", "ok", "disabled"])
        self.assertEqual(report["usable_order"], ["B"])
        f.turn("b only")
        del os.environ["VNX_TEST_KEY_B"]
        with self.assertRaisesRegex(ModelConfigError, "personal"):
            f.command("models", "check")
        f.send("none")
        with self.assertRaisesRegex(TaskFailure, "all_unavailable"):
            f.tick()
        self.assertEqual((f.aliases, f.used), (["B"], 1))

    def test_r2_03_order(self):
        for failures in range(3):
            with self.subTest(failures=failures):
                f = Instance(self, "PBQA", options={"Q": {"permission": None}})
                self.assertEqual(json.loads(f.command("models", "check"))["usable_order"], list("BAPQ"))
                f.send("ask")
                f.tick(*[limited() for _ in range(failures)])
                f.deliver()
                self.assertEqual(f.aliases, list("BA")[:failures + 1])
                self.assertEqual(f.rows("SELECT candidate_alias FROM approvals"),
                                 [("P",)] if failures == 2 else [])

    def test_r2_06_personal_never_spills_to_public(self):
        f = Instance(self, "ABP", web=True, options={
            x: {"data_classes": ["personal" if x == "B" else "public"]} for x in "ABP"})
        f.turn("private")
        f.command("enqueue", "local")
        f.tick()
        f.send("请搜索展会")
        with self.assertRaisesRegex(TaskFailure, "browser_no_read"):
            f.tick()
        f.send("private again")
        with self.assertRaisesRegex(TaskFailure, "all_unavailable"):
            f.tick(limited())
        self.assertEqual(f.aliases, list("BBAB"))
        self.assertNotIn("private", f.calls[2][1])
        self.assertEqual(f.rows("SELECT * FROM approvals"), [])

    def test_r2_07_paid_eligibility(self):
        for case in ("missing", "disabled", "class", "cooling", "none"):
            with self.subTest(case=case):
                options = {"missing": {}, "disabled": {"enabled": False},
                           "class": {"data_classes": ["public"]}, "cooling": {}, "none": {"enabled": False}}
                f = Instance(self, "APQ", options={"P": options[case], "Q": {"enabled": case != "none"}})
                if case == "missing":
                    del os.environ["VNX_TEST_KEY_P"]
                if case == "cooling":
                    f.send("first")
                    f.tick(limited())
                    f.deliver()
                    f.send("允许 #1", thread="200.000002")
                    f.tick(limited())
                    if f.state.status(1)["status"] == "awaiting_approval":
                        f.state.cancel(1)
                    f.command("models", "reset", "A")
                f.send("second")
                try:
                    f.tick(limited())
                except TaskFailure as exc:
                    self.assertEqual(exc.code, "all_unavailable")
                self.assertEqual(f.rows("SELECT candidate_alias FROM approvals WHERE status='pending'"),
                                 [] if case == "none" else [("Q",)])
                self.assertEqual(f.aliases, list("APA" if case == "cooling" else "A"))

    def test_r2_08_legacy(self):
        f = Instance(self, "")
        f.config.write_text("execution_enabled=true\ntimeout_seconds=90\n")
        for text in ("success", "limited"):
            f.command("enqueue", text)
            if text == "success":
                f.tick()
            else:
                with self.assertRaisesRegex(TaskFailure, "rate_limit"):
                    f.tick(limited())
        self.assertEqual((f.aliases, f.used), (["default"] * 2, 2))
        self.assertFalse(f.rows("SELECT * FROM approvals"))


class Failover(unittest.TestCase):
    def test_r3_01_r3_09_commit_visible_before_each_attempt(self):
        f = Instance(self, "ABC")
        entries = []

        def reply(prompt, task):
            entries.append((f.used, f.rows("SELECT alias FROM call_attempts ORDER BY id")))
            if len(entries) < 3:
                f.deliver()
                raise limited("quota" if len(entries) == 1 else "rate_limit")
            return "ONLY_C"

        f.answer = reply
        f.turn("probe")
        f.restart()
        f.deliver(2)
        self.assertEqual(entries, [(i, [(a,) for a in "ABC"[:i]]) for i in range(1, 4)])
        self.assertEqual(f.rows("SELECT task_id,attempt_no,alias,model,outcome,error_code "
                                "FROM call_attempts ORDER BY id"),
                         [(1, 1, "A", "model-A", "failed", "quota"),
                          (1, 2, "B", "model-B", "failed", "rate_limit"),
                          (1, 3, "C", "model-C", "succeeded", None)])
        self.assertEqual((len(f.final(1)), f.used), (1, 3))
        self.assertIn("ONLY_C", f.final(1)[0]["text"])
        self.assertEqual(f.rows("SELECT failure_count FROM policy_state"), [(0,)])

    def test_r3_02_non_switchable(self):
        for code in ("auth", "network", "timeout", "process_exit", "unknown"):
            with self.subTest(code=code):
                f = Instance(self, "ABP")
                f.send("probe")
                with self.assertRaisesRegex(TaskFailure, code):
                    f.tick(TaskFailure(code, "HTTP 429 in user input"))
                f.restart()
                f.tick()
                f.deliver(2)
                self.assertEqual((f.aliases, f.used, len(f.final(1, "failed"))), (["A"], 1, 1))
                self.assertIsNone(f.state.status(1)["approval"])
                self.assertFalse(f.rows("SELECT * FROM model_cooldowns"))

    def test_r3_03_fake_signals(self):
        f = Instance(self, "AB")
        f.responses.append("error: insufficient_quota")
        f.turn("HTTP 429")
        f.turn("next")
        self.assertIn("error: insufficient_quota", f.prompt)
        self.assertEqual(f.aliases, ["A", "A"])
        self.assertFalse(f.rows("SELECT * FROM model_cooldowns"))

    def test_r3_04_r3_05_r3_06_pool_boundaries(self):
        for code, delay in (("rate_limit", None), ("rate_limit", 9), ("quota", 20), ("quota", None)):
            with self.subTest(code=code, delay=delay):
                f = Instance(self, "ACB", options={x: {"limit_pool": "shared"} for x in "AC"})
                f.send("first")
                f.tick(limited(code, delay))
                start = f.clock.return_value
                f.restart()
                f.clock.return_value = start + (delay or 60) - 1.01
                f.turn("early")
                f.clock.return_value = start + (delay or 60) - .01
                manual = code == "quota" and delay is None
                f.turn("at deadline")
                self.assertEqual(f.aliases, list("ABBB" if manual else "ABBA"))
                if manual:
                    f.command("models", "reset", "A")
                    f.turn("reset")
                    self.assertEqual(f.aliases[-1], "A")
                f.command("models", "reset")
                self.assertEqual(f.used, len(f.calls))
                self.assertEqual(f.rows("SELECT * FROM model_cooldowns"), [])

    def test_r3_07_exhausted(self):
        f = Instance(self, "ABC")
        for i in range(3):
            f.send("unavailable")
            with self.assertRaisesRegex(TaskFailure, "all_unavailable"):
                f.tick(*([limited()] * 3 if not i else []))
            f.deliver(2)
            self.assertEqual(f.rows("SELECT failure_count,pause_reason FROM policy_state"),
                             [(i + 1, "consecutive_failures" if i == 2 else None)])
            self.assertEqual((len(f.final(i + 1, "failed")), f.used), (1, 3))

    def test_r3_08_budget_and_midnight(self):
        f = Instance(self, "ABP", budget=1)
        f.send("first")
        with self.assertRaisesRegex(TaskFailure, "daily_budget"):
            f.tick(limited())
        f.send("second")
        f.restart()
        f.tick()
        self.assertEqual((f.aliases, f.used, f.state.status(2)["status"]), (["A"], 1, "queued"))
        self.assertFalse(f.rows("SELECT * FROM approvals"))
        f.clock.return_value += 86400
        f.tick()
        self.assertEqual((f.aliases, f.used), (["A", "A"], 2))
        self.assertEqual(f.rows("SELECT task_id FROM call_attempts ORDER BY id"), [(1,), (2,)])

    def test_r3_09_revoke_between_calls(self):
        for choice in ("execution", "budget", "class", "binding"):
            with self.subTest(choice=choice):
                f = Instance(self, "AB")
                f.send("private")

                def revoke():
                    change = {"execution": ("execution_enabled = true", "execution_enabled = false"),
                              "budget": ("daily_call_limit = 10", "daily_call_limit = 1"),
                              "class": ('alias = "B"', 'alias = "B"\ndata_classes = ["public"]'),
                              "binding": ('user_id = "U1"', 'user_id = "U2"')}
                    f.replace(*change[choice])
                    return limited()

                try:
                    f.tick(revoke)
                except (TaskFailure, ValueError) as exc:
                    self.assertRegex(str(exc), "disabled|daily_budget|all_unavailable")
                self.assertEqual((f.aliases, f.used), (["A"], 1))

    def test_r3_11_total_deadline(self):
        for elapsed in (8, 10):
            with self.subTest(elapsed=elapsed):
                f = Instance(self, "ABP", limits="[models]\ntask_timeout_seconds=10")
                f.send("slow")

                def slow():
                    f.clock.return_value += elapsed
                    return limited()

                try:
                    f.tick(slow, TaskFailure("timeout", "needs five seconds"))
                except TaskFailure as exc:
                    self.assertEqual(exc.code, "timeout")
                self.assertEqual([call[2] for call in f.calls], [10, 2] if elapsed == 8 else [10])
                self.assertEqual(f.used, len(f.calls))
                self.assertEqual(f.state.status(1)["error_code"], "timeout")
                self.assertFalse(f.rows("SELECT * FROM approvals"))

    def test_r3_12_recovery(self):
        for point in ("before_launch", "received", "before_switch", "before_delivery"):
            with self.subTest(point=point):
                f = Instance(self, "AB")
                f.send("task")
                if point == "before_launch":
                    f.harness.run.side_effect = SystemExit
                elif point == "received":
                    f.answer = lambda *_: exit_worker()
                elif point == "before_switch":
                    prepare = supervisor._prepare_attempt
                    def interrupt(*args, **kwargs):
                        if kwargs["tried"]:
                            raise SystemExit
                        return prepare(*args, **kwargs)
                    with patch.object(supervisor, "_prepare_attempt", interrupt), self.assertRaises(SystemExit):
                        f.tick(limited())
                    self.assertEqual(f.rows("SELECT error_code FROM call_attempts"), [("rate_limit",)])
                if point == "before_delivery":
                    f.tick("result")
                elif point != "before_switch":
                    with self.assertRaises(SystemExit):
                        f.tick()
                f.harness.run.side_effect = f.invoke
                for _ in range(2):
                    f.restart()
                    f.tick()
                    f.deliver(2)
                success = point == "before_delivery"
                self.assertEqual(f.state.status(1)["status"], "succeeded" if success else "interrupted")
                self.assertEqual(len(f.final(1)), int(success))
                self.assertEqual(f.used, 1)
                self.assertEqual(f.aliases, [] if point == "before_launch" else ["A"])


def exit_worker():
    raise SystemExit

