"""Cron expressions, schedule CLI and schedule materialization."""

import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from vardnox.core.gateway import cli
from vardnox.core.schedule import CronError, initial_due, next_cron, parse_cron
from vardnox.core.scheduler import work
from vardnox.core.state import State
from vardnox.editions import load_harness
from vardnox.home import initialize


@contextmanager
def utc():
    try:
        with patch.dict(os.environ, TZ="UTC"):
            time.tzset()
            yield
    finally:
        time.tzset()


class CronTests(unittest.TestCase):
    def next_utc(self, expr, after):
        return datetime.fromtimestamp(next_cron(parse_cron(expr), after.timestamp()))

    def test_next_occurrences_in_utc(self):
        with utc():
            self.assertEqual(
                self.next_utc("0 9 * * *", datetime(2026, 1, 1, 8, 59, 30)),
                datetime(2026, 1, 1, 9, 0),
            )
            self.assertEqual(  # Strictly after the exact matching minute.
                self.next_utc("0 9 * * *", datetime(2026, 1, 1, 9, 0)),
                datetime(2026, 1, 2, 9, 0),
            )
            self.assertEqual(
                self.next_utc("*/15 * * * *", datetime(2026, 1, 1, 10, 7)),
                datetime(2026, 1, 1, 10, 15),
            )
            self.assertEqual(  # 2026-01-02 is a Friday; next weekday is Monday.
                self.next_utc("0 9-17/2 * * 1-5", datetime(2026, 1, 2, 17, 30)),
                datetime(2026, 1, 5, 9, 0),
            )
            self.assertEqual(  # Sunday can be 0 or 7.
                self.next_utc("0 12 * * 7", datetime(2026, 1, 1, 0, 0)),
                datetime(2026, 1, 4, 12, 0),
            )
            self.assertEqual(  # Restricted day-of-month OR weekday.
                self.next_utc("0 0 13 * 5", datetime(2026, 1, 1, 0, 0)),
                datetime(2026, 1, 2, 0, 0),
            )
            self.assertEqual(
                self.next_utc("0 0 13 * *", datetime(2026, 1, 1, 0, 0)),
                datetime(2026, 1, 13, 0, 0),
            )
            self.assertEqual(  # Leap day within the search horizon.
                self.next_utc("0 0 29 2 *", datetime(2026, 3, 1, 0, 0)),
                datetime(2028, 2, 29, 0, 0),
            )

    def test_invalid_expressions(self):
        for expr in ("", "* * * *", "60 * * * *", "* 24 * * *", "* * 0 * *",
                     "*/0 * * * *", "5-1 * * * *", "* * * 13 *", "* * * * 8",
                     "a * * * *", "1,,2 * * * *", "1-2-3 * * * *", "* * * * */"):
            with self.subTest(expr=expr):
                with self.assertRaises(CronError):
                    parse_cron(expr)
        with utc(), self.assertRaisesRegex(CronError, "no occurrence"):
            next_cron(parse_cron("0 0 31 2 *"), datetime(2026, 1, 1).timestamp())


class ScheduleCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "home"
        self.enterContext(patch.dict(os.environ, PATH=tmp.name))
        self.call("init")

    def call(self, *args):
        with redirect_stdout(io.StringIO()) as out:
            cli(load_harness, ["--home", str(self.home), *map(str, args)])
        return out.getvalue().strip()

    def test_add_list_pause_resume_remove(self):
        before = time.time()
        every_id = int(self.call("schedule", "add", "hourly task", "--every", "3600"))
        cron_id = int(self.call("schedule", "add", "daily task", "--cron", "0 9 * * *"))
        rows = json.loads(self.call("schedule", "list"))
        self.assertEqual([row["id"] for row in rows], [every_id, cron_id])
        every = rows[0]
        self.assertEqual(every["task"], "hourly task")
        self.assertEqual(every["kind"], "every")
        self.assertEqual(every["spec"], "3600")
        self.assertTrue(every["enabled"])
        self.assertGreaterEqual(every["next_due"], before + 3600)
        self.assertIsNone(every["last_enqueued"])
        self.assertEqual(rows[1]["kind"], "cron")
        self.assertEqual(rows[1]["spec"], "0 9 * * *")

        self.call("schedule", "pause", every_id)
        self.assertFalse(json.loads(self.call("schedule", "list"))[0]["enabled"])
        with self.assertRaisesRegex(ValueError, "already paused"):
            self.call("schedule", "pause", every_id)
        self.call("schedule", "resume", every_id)
        resumed = json.loads(self.call("schedule", "list"))[0]
        self.assertTrue(resumed["enabled"])
        self.assertGreater(resumed["next_due"], time.time())
        with self.assertRaisesRegex(ValueError, "already enabled"):
            self.call("schedule", "resume", every_id)
        self.call("schedule", "remove", cron_id)
        self.assertEqual(len(json.loads(self.call("schedule", "list"))), 1)
        for action in ("pause", "resume", "remove"):
            with self.subTest(action=action):
                with self.assertRaisesRegex(ValueError, "missing|Unknown"):
                    self.call("schedule", action, "999")

    def test_validation(self):
        with self.assertRaisesRegex(ValueError, "Empty task"):
            self.call("schedule", "add", "  ", "--every", "60")
        with self.assertRaisesRegex(ValueError, "60 to 31536000"):
            self.call("schedule", "add", "x", "--every", "30")
        with self.assertRaisesRegex(ValueError, "5 fields"):
            self.call("schedule", "add", "x", "--cron", "bad")
        with self.assertRaisesRegex(ValueError, "no occurrence"):
            self.call("schedule", "add", "x", "--cron", "0 0 31 2 *")
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.call("schedule", "add", "x", "--every", "60", "--cron", "0 9 * * *")


class MaterializeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "home"
        initialize(self.home)
        self.state = State(self.home)
        self.addCleanup(self.state.db.close)

    def test_slow_worker_keeps_one_pending_per_rule_and_preserves_cadence(self):
        for _ in range(2):
            self.state.add_schedule("same", "every", "60", 1000)
        self.state.enqueue("same", 990)
        for i in range(10):
            now = 1000 + i * 90
            self.state.materialize(now)
            job = self.state.claim(now)
            self.state.finish(job["id"], "succeeded")
        pending = [row for row in self.state.status(None) if row["status"] == "queued"]
        self.assertEqual(len(pending), 1)
        self.assertEqual([row["next_due"] for row in self.state.list_schedules()], [1840, 1840])
        self.assertEqual(len(self.state.materialize(1840)), 1)
        self.assertEqual(self.state.materialize(1900), [])
        rows = self.state.list_schedules()
        self.assertEqual([row["next_due"] for row in rows], [1960, 1960])
        self.assertTrue(all(row["last_enqueued"] <= 1840 for row in rows))

    def test_pending_survives_reopen_and_releases_slot_on_cancel_or_claim(self):
        rule = self.state.add_schedule("same", "cron", "* * * * *", 960)
        first, = self.state.materialize(960)
        other = State(self.home)
        self.addCleanup(other.db.close)
        self.assertEqual(other.materialize(1080), [])
        self.assertEqual(other.list_schedules()[0]["last_enqueued"], 960)
        other.cancel(first)
        second, = self.state.materialize(1140)
        self.assertEqual(self.state.claim(1140)["id"], second)
        third, = self.state.materialize(1200)
        self.assertEqual(other.status(third)["schedule_id"], rule)
        self.assertEqual(other.materialize(1260), [])
        self.state.remove_schedule(rule)
        replacement = self.state.add_schedule("same", "every", "60", 1320)
        self.assertNotEqual(replacement, rule)
        self.assertEqual(len(other.materialize(1320)), 1)
        self.assertEqual(other.status(third)["schedule_id"], rule)

    def test_resume_serializes_read_and_update_against_removal(self):
        rule = self.state.add_schedule("original", "every", "60", 1000)
        self.state.pause_schedule(rule)
        other = State(self.home)
        self.addCleanup(other.db.close)
        other.db.execute("PRAGMA busy_timeout=0")

        def attempt_removal(*args):
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                other.remove_schedule(rule)
            return initial_due(*args)

        with patch("vardnox.core.state.initial_due", side_effect=attempt_removal):
            self.state.resume_schedule(rule, 2000)
        self.assertEqual(other.list_schedules()[0]["next_due"], 2060)
        other.remove_schedule(rule)
        new = other.add_schedule("replacement", "every", "3600", 5600)
        other.pause_schedule(new)
        with self.assertRaises(ValueError):
            self.state.resume_schedule(rule, 2000)
        self.assertFalse(other.list_schedules()[0]["enabled"])

    def test_sparse_cron_does_not_block_worker_or_lose_current_run(self):
        with utc():
            expr = "0 9 */30 2 1"
            due = initial_due("cron", expr, datetime(2026, 12, 25).timestamp())
            self.assertEqual(datetime.fromtimestamp(due), datetime(2027, 2, 1, 9))
            self.state.add_schedule("sparse", "cron", expr, due)
            manual = self.state.enqueue("manual", due - 1)
            (self.home / "config.toml").write_text("execution_enabled = true\ntimeout_seconds = 5\n")
            harness = Mock()
            harness.run.return_value = "done"
            with patch("time.time", return_value=due):
                work(self.home, self.state, lambda config: harness, once=True)
            self.assertEqual(self.state.status(manual)["result"], "done")
            row = self.state.list_schedules()[0]
            self.assertEqual(datetime.fromtimestamp(row["next_due"]), datetime(2038, 2, 1, 9))
            self.assertEqual(self.state.claim(due)["task"], "sparse")

    def test_bad_rule_paused_without_rolling_back_good_rules(self):
        broken = self.state.add_schedule("bad", "cron", "not valid", 1000)
        self.state.add_schedule("bad interval", "every", "0", 1000)
        self.state.add_schedule("good", "every", "60", 1000)
        self.assertEqual(len(self.state.materialize(1000)), 1)
        self.assertEqual(self.state.claim(1000)["task"], "good")
        for row in self.state.list_schedules()[:2]:
            self.assertFalse(row["enabled"])
            self.assertTrue(row["last_error"])
        self.assertEqual(len(self.state.materialize(1060)), 1)
        self.state.db.execute("UPDATE schedules SET spec='* * * * *' WHERE id=?", (broken,))
        self.state.resume_schedule(broken, 1060)
        self.assertIsNone(self.state.list_schedules()[0]["last_error"])

    def test_missed_interval_runs_collapse_and_keep_cadence(self):
        now = 1_000_000.0
        self.state.add_schedule("tick", "every", "60", next_due=now - 600)
        created = self.state.materialize(now)
        self.assertEqual(len(created), 1)
        task = self.state.db.execute("SELECT * FROM tasks WHERE id=?", (created[0],)).fetchone()
        self.assertEqual(task["task"], "tick")
        self.assertEqual(task["due"], now)
        row = self.state.list_schedules()[0]
        self.assertEqual(row["last_enqueued"], now)
        self.assertEqual(row["next_due"], now + 60)
        self.assertEqual(self.state.materialize(now), [])
        self.assertEqual(len(self.state.list_schedules()), 1)

    def test_cron_materialization_and_paused_schedule(self):
        with utc():
            now = datetime(2026, 1, 1, 9, 0, 5).timestamp()
            self.state.add_schedule("daily", "cron", "0 9 * * *",
                                    next_due=datetime(2026, 1, 1, 9, 0).timestamp())
            paused = self.state.add_schedule("paused", "every", "60", next_due=now - 10)
            self.state.pause_schedule(paused)
            created = self.state.materialize(now)
            self.assertEqual(len(created), 1)
            rows = self.state.list_schedules()
            self.assertEqual(rows[0]["next_due"], datetime(2026, 1, 2, 9, 0).timestamp())
            self.assertFalse(rows[1]["enabled"])
            self.assertEqual(rows[1]["next_due"], now - 10)
            self.assertEqual(rows[1]["last_enqueued"], None)
