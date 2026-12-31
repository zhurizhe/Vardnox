"""Offline contracts for durable gates, conservative call accounting and recovery."""

import io
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from vardnox.core.errors import TaskFailure
from vardnox.core.gateway import cli
from vardnox.core.policy import PolicyConfig, load_policy
from vardnox.core.scheduler import work
from vardnox.core.state import State
from vardnox.core.supervisor import execute
from vardnox.home import initialize

NOW = datetime(2027, 1, 1, 12, tzinfo=timezone.utc).timestamp()


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(self.temp) / 'home'
        initialize(self.home)
        self.config = self.home / 'config.toml'
        self.configure()
        self.state = State(self.home)
        self.addCleanup(lambda: self.state.db.close())
        self.enterContext(patch('time.time', return_value=NOW))
        self.enterContext(redirect_stderr(io.StringIO()))

    def configure(self, threshold=3, limit=10):
        self.config.write_text(f"execution_enabled = true\ntimeout_seconds = 5\n"
                               f"[policy]\nfailure_threshold = {threshold}\ndaily_call_limit = {limit}\n")

    def apply(self, threshold=3, limit=10, now=NOW):
        with self.state.write_transaction():
            self.state.policy.configure(PolicyConfig(threshold, limit), now)

    def snapshot(self, now=NOW):
        return self.state.policy.snapshot(now)

    def reopen(self):
        self.state.db.close()
        self.state = State(self.home)

    def task(self, rule=None, *, running=False):
        key = self.state.enqueue('PRIVATE_SENTINEL https://private.invalid /private/path SECRET=token', NOW)
        self.state.db.execute("UPDATE tasks SET schedule_id=?,status=? WHERE id=?",
                              (rule, "running" if running else "queued", key))
        return key

    def finish(self, status="failed", rule=None, code="process_exit"):
        key = self.task(rule, running=True)
        self.state.finish(key, status, error_code=code, error='PRIVATE_SENTINEL')
        return key

    def rule(self):
        return self.state.add_schedule('private recurring task', 'every', '60', NOW)

    def reserve(self, key, threshold=3, limit=10):
        return self.state.reserve_attempt(key, PolicyConfig(threshold, limit))

    def tick(self, harness=None, once=True):
        harness = harness or Mock()
        harness.run.return_value = 'done'
        with redirect_stdout(io.StringIO()) as out:
            work(self.home, self.state, lambda config: harness, once=once)
        return (harness, out.getvalue())

    def test_positive_config_only_and_legacy_defaults(self):
        self.assertEqual(load_policy({}), PolicyConfig())
        for value in (0, -1, True, 1.5, "3", None, 2**63):
            for key in ("daily_call_limit", "failure_threshold"):
                with self.subTest(value=value, key=key), self.assertRaises(ValueError):
                    load_policy({'policy': {key: value}})
        for value in ([], None, {"typo": 1}):
            with self.assertRaises(ValueError):
                load_policy({'policy': value})
        self.assertEqual(load_policy({'policy': {'failure_threshold': 1}}).daily_call_limit, 10)

    def test_failures_interruptions_duplicate_finish_and_reopen(self):
        first = self.finish()
        self.finish('interrupted')
        self.state.cancel(self.task())
        second = self.finish()
        self.assertEqual(self.snapshot()['failure_count'], 2)
        self.assertEqual(self.snapshot()['blocked_reasons'], [])
        self.reopen()
        self.state.finish(second, 'failed', error_code='auth')
        self.state.recover()
        self.assertEqual(self.snapshot()['failure_count'], 2)
        third = self.finish(code='context')
        self.assertEqual(self.snapshot()['trigger_task_id'], third)
        self.reopen()
        self.assertEqual(self.snapshot()['blocked_reasons'], ['consecutive_failures'])
        self.assertEqual(len([e for e in self.state.policy.events() if e['type'] == 'task_failed']), 3)
        self.state.finish(first, 'succeeded', result='late duplicate')
        self.assertEqual(self.snapshot()['failure_count'], 3)

    def test_success_resets_counters_but_does_not_clear_existing_pause(self):
        rule = self.rule()
        self.finish(rule=rule)
        self.finish(rule=rule)
        self.finish('succeeded', rule=rule)
        self.assertEqual(self.snapshot()['failure_count'], 0)
        self.assertEqual(self.state.list_schedules()[0]['failure_count'], 0)
        for _ in range(3):
            self.finish(rule=rule)
        self.finish('succeeded', rule=rule)
        self.assertEqual(self.snapshot()['failure_count'], 0)
        self.assertEqual(self.snapshot()['blocked_reasons'], ['consecutive_failures'])
        self.assertEqual(self.state.list_schedules()[0]['auto_pause_reason'], 'consecutive_failures')

    def test_independent_rule_pause_skips_head_and_requires_separate_resume(self):
        a, b = (self.rule(), self.rule())
        for _ in range(2):
            self.finish(rule=a)
            self.finish('succeeded', rule=b)
        self.finish(rule=a)
        blocked = self.task(a)
        manual = self.task()
        self.assertEqual(self.snapshot()['failure_count'], 1)
        self.assertEqual(self.snapshot()['blocked_task_ids'], [blocked])
        self.assertEqual(self.state.claim(NOW)['id'], manual)
        with self.assertRaisesRegex(ValueError, "cancel.*resume"):
            self.state.remove_schedule(a)
        with self.state.write_transaction():
            self.state.policy.resume(NOW)
        self.assertEqual(self.state.list_schedules()[0]['failure_count'], 3)
        self.state.resume_schedule(a, NOW)
        self.assertGreater(self.state.list_schedules()[0]['next_due'], NOW)
        self.assertEqual(self.state.claim(NOW)['id'], blocked)
        self.assertEqual(self.state.list_schedules()[0]['failure_count'], 0)

    def test_rule_resume_does_not_resume_instance_and_cancel_allows_delete(self):
        rule = self.rule()
        for _ in range(3):
            self.finish(rule=rule)
        queued = self.task(rule)
        with self.assertRaisesRegex(ValueError, "already paused"):
            self.state.pause_schedule(rule)
        self.state.resume_schedule(rule, NOW)
        self.assertIsNone(self.state.claim(NOW))
        self.assertEqual(self.snapshot()['blocked_reasons'], ['consecutive_failures'])
        self.state.db.execute("UPDATE schedules SET enabled=0,auto_pause_reason='consecutive_failures' WHERE id=?", (rule,))
        self.state.cancel(queued)
        self.state.remove_schedule(rule)
        self.assertEqual(self.state.status(queued)['status'], 'cancelled')

    def test_lower_threshold_checks_existing_counts_raise_does_not_resume(self):
        rule = self.rule()
        self.finish(rule=rule)
        self.finish(rule=rule)
        self.state.pause_schedule(rule)
        self.assertEqual(self.state.list_schedules()[0]['failure_count'], 2)
        self.apply(threshold=2)
        self.apply(threshold=100, now=NOW + 86400)
        self.assertEqual(self.snapshot(NOW + 86400)['blocked_reasons'], ['consecutive_failures'])
        self.assertEqual(self.state.list_schedules()[0]['auto_pause_reason'], 'consecutive_failures')
        with self.state.write_transaction():
            self.state.policy.resume(NOW)
        self.assertEqual(self.state.list_schedules()[0]['failure_count'], 2)

    def test_budget_shared_manual_rule_no_refund_duplicate_reserve(self):
        rule = self.rule()
        for owner in (None, rule):
            key = self.task(owner, running=True)
            self.assertTrue(self.reserve(key, limit=2))
            with self.assertRaisesRegex(RuntimeError, "charged"):
                self.reserve(key, limit=2)
            self.state.finish(key, 'interrupted')
        self.assertEqual(self.snapshot()['used'], 2)
        self.assertIsNone(self.state.claim(NOW))
        self.reopen()
        with self.state.write_transaction():
            self.state.policy.resume(NOW)
        self.assertEqual(self.snapshot()['used'], 2)
        self.assertEqual(self.snapshot()['blocked_reasons'], ['daily_budget'])
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM call_attempts').fetchone()[0], 2)

    def test_utc_midnight_completion_and_budget_rollover_preserves_failure_pause(self):
        midnight = datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp()
        key = self.task(running=True)
        with patch('time.time', return_value=midnight - 0.001):
            self.assertTrue(self.reserve(key, limit=1))
        with patch('time.time', return_value=midnight + 1):
            self.state.finish(key, 'succeeded')
        self.assertEqual(self.state.db.execute('SELECT day FROM call_attempts').fetchone()[0], '2027-01-01')
        self.apply(limit=1, now=midnight)
        self.assertEqual(self.snapshot(midnight)['used'], 0)
        self.assertEqual(self.snapshot(midnight)['blocked_reasons'], [])
        for _ in range(3):
            self.finish()
        self.apply(limit=1, now=midnight + 86400)
        self.assertEqual(self.snapshot(midnight + 86400)['blocked_reasons'], ['consecutive_failures'])

    def test_clock_rollback_latches_until_corrected_and_explicit_resume(self):
        future = NOW + 86400
        key = self.task(running=True)
        with patch('time.time', return_value=future):
            self.reserve(key)
        self.reopen()
        self.apply(now=NOW)
        self.apply(now=NOW)
        self.assertEqual(self.snapshot()['blocked_reasons'], ['clock_rollback'])
        self.assertEqual(len([e for e in self.state.policy.events() if e['type'] == 'clock_paused']), 1)
        with self.assertRaisesRegex(ValueError, "clock"):
            with self.state.write_transaction():
                self.state.policy.resume(NOW)
        self.apply(now=future)
        self.assertEqual(self.snapshot(future)['blocked_reasons'], ['clock_rollback'])
        with self.state.write_transaction():
            self.state.policy.resume(future)
        self.assertEqual(self.snapshot(future)['blocked_reasons'], [])
        self.assertEqual(self.snapshot(future)['used'], 1)

    def test_budget_config_changes_preserve_ledger_and_do_not_repeat_alerts(self):
        self.reserve(self.task(running=True), limit=3)
        self.apply(limit=1)
        self.apply(limit=1)
        self.assertEqual(self.snapshot()['blocked_reasons'], ['daily_budget'])
        self.apply(limit=2)
        self.assertEqual(self.snapshot()['used'], 1)
        self.assertEqual(self.snapshot()['blocked_reasons'], [])
        events = self.state.policy.events()
        self.assertEqual(len([e for e in events if e['type'] == 'budget_exhausted']), 1)
        self.assertTrue(any((e['type'] == 'daily_call_limit_changed' and e['limit_value'] == 2 for e in events)))

    def test_finish_event_failure_rolls_back_task_counters_and_pause(self):
        key = self.task(running=True)
        self.state.db.execute("""CREATE TRIGGER deny_event BEFORE INSERT ON policy_events
            BEGIN SELECT RAISE(ABORT, 'synthetic event failure'); END""")
        with self.assertRaises(sqlite3.Error):
            self.state.finish(key, 'failed', error_code='context')
        self.assertEqual(self.state.status(key)['status'], 'running')
        self.assertEqual(self.snapshot()['failure_count'], 0)
        self.state.db.execute('DROP TRIGGER deny_event')
        self.state.finish(key, 'failed', error_code='context')
        self.assertEqual(self.snapshot()['failure_count'], 1)

    def test_events_contain_only_safe_metadata_and_survive_reopen(self):
        for code in ('PRIVATE_SENTINEL', 'auth', 'context'):
            self.finish(code=code)
        events = self.state.policy.events()
        self.reopen()
        self.assertEqual(events, self.state.policy.events())
        text = json.dumps(events)
        for forbidden in ("PRIVATE_SENTINEL", "private.invalid", "/private/path", "SECRET=token"):
            self.assertNotIn(forbidden, text)
        self.assertEqual(events[0]['error_code'], 'unknown')
        self.assertTrue(self.state.policy.events(after=events[0]['id'], limit=1))

    def test_paused_worker_skips_loader_and_preflight_and_poll_does_not_write(self):
        for _ in range(3):
            self.finish()
        self.task()
        rule = self.rule()
        loader = Mock(side_effect=AssertionError('must not load harness'))
        tasks_before = self.state.db.execute('SELECT count(*) FROM tasks').fetchone()[0]
        events = self.state.policy.events()
        with redirect_stdout(io.StringIO()) as out, patch("vardnox.core.scheduler.time.sleep", side_effect=[None, None, KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                work(self.home, self.state, loader, once=False)
        self.assertIn('Blocked, not executed', out.getvalue())
        loader.assert_not_called()
        self.assertEqual(self.state.policy.events(), events)
        # Worker presence heartbeats are the only writes allowed while blocked.
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM tasks').fetchone()[0],
                         tasks_before)
        self.assertEqual(self.state.materialize(NOW), [])
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM tasks WHERE schedule_id=?', (rule,)).fetchone()[0], 0)

    def test_budget_gate_waits_before_preflight_and_once_reports_blocked(self):
        self.configure(limit=1)
        self.reserve(self.task(running=True), limit=1)
        self.state.recover()
        queued = self.task()
        harness, out = self.tick()
        self.assertIn('Blocked, not executed', out)
        harness.check.assert_not_called()
        harness.run.assert_not_called()
        self.assertEqual(self.state.status(queued)['status'], 'queued')

    def test_context_failure_and_preflight_do_not_charge(self):
        key = self.task()
        (self.home / 'constitution/CONSTITUTION.md').write_text('')
        harness = Mock()
        with self.assertRaises(TaskFailure):
            self.tick(harness)
        self.assertEqual(self.state.status(key)['error_code'], 'context')
        harness.run.assert_not_called()
        self.assertEqual(self.snapshot()['used'], 0)
        self.task()
        harness.check.side_effect = RuntimeError('offline preflight failure')
        with self.assertRaises(RuntimeError):
            self.tick(harness)
        self.assertEqual(self.snapshot()['failure_count'], 1)
        self.assertEqual(self.snapshot()['used'], 0)

    def test_reservation_is_committed_before_actual_harness_entry(self):
        key = self.task()
        harness = Mock()

        def entry(*args, **kwargs):
            with sqlite3.connect(self.home / "tasks/state.sqlite3") as db:
                self.assertEqual(db.execute('SELECT task_id FROM call_attempts').fetchone()[0], key)
                self.assertEqual(db.execute('SELECT used FROM policy_days').fetchone()[0], 1)
            return 'committed'
        harness.run.side_effect = entry
        self.tick(harness)
        self.assertEqual(self.state.status(key)['result'], 'committed')

    def test_final_budget_check_restores_only_uncharged_claim_to_queue(self):
        self.configure(limit=2)
        self.reserve(self.task(running=True), limit=2)
        self.state.recover()
        key = self.task()
        job = self.state.claim(NOW)
        harness = Mock()

        def prepared(*args):
            self.configure(limit=1)
            return 'prepared'
        with patch("vardnox.core.supervisor.compose", side_effect=prepared):
            self.assertFalse(execute(self.home, self.state, harness, job, 5, lock_fd=0, config={}))
        harness.run.assert_not_called()
        self.assertEqual(self.state.status(key)['status'], 'queued')
        self.assertIsNone(self.state.status(key)['started'])
        self.assertEqual(self.snapshot()['used'], 1)

    def test_unwritable_and_failed_reservation_never_enter_harness(self):
        key = self.task()
        job = self.state.claim(NOW)
        harness = Mock()
        self.state.db.execute('PRAGMA query_only=ON')
        with self.assertRaises(sqlite3.Error):
            execute(self.home, self.state, harness, job, 5, lock_fd=0, config={})
        harness.run.assert_not_called()
        self.state.db.execute('PRAGMA query_only=OFF')
        self.state.db.execute("""CREATE TRIGGER deny_charge BEFORE INSERT ON call_attempts
            BEGIN SELECT RAISE(ABORT,'PRIVATE_SENTINEL'); END""")
        with self.assertRaises(TaskFailure) as caught:
            execute(self.home, self.state, harness, job, 5, lock_fd=0, config={})
        self.assertEqual(caught.exception.code, 'local_io')
        self.assertNotIn('PRIVATE_SENTINEL', str(caught.exception))
        harness.run.assert_not_called()
        self.assertEqual(self.snapshot()['used'], 0)
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM call_attempts').fetchone()[0], 0)

    def test_invalid_settings_stop_before_loader(self):
        self.task()
        self.config.write_text('execution_enabled=true\ntimeout_seconds=5\n[policy]\ndaily_call_limit=0\n')
        loader = Mock()
        with self.assertRaises(ValueError):
            work(self.home, self.state, loader, once=True)
        loader.assert_not_called()
        self.assertEqual(self.snapshot()['used'], 0)

    def test_status_events_are_read_only_and_resume_is_explicit(self):
        for _ in range(3):
            self.finish()
        key = self.task()
        events = self.state.policy.events()

        def call(*args):
            with redirect_stdout(io.StringIO()) as out:
                cli(Mock(side_effect=AssertionError('no harness')), ['--home', str(self.home), 'policy', *args])
            return json.loads(out.getvalue())
        self.assertEqual(call('status')['blocked_task_ids'], [key])
        self.assertEqual(call('events'), events)
        self.assertEqual(self.state.policy.events(), events)
        self.assertEqual(call('resume')['blocked_reasons'], [])
        self.assertEqual(self.state.status(key)['status'], 'queued')

    def test_failed_commit_cannot_release_a_call(self):
        key = self.task()
        job = self.state.claim(NOW)
        harness = Mock()
        self.state.db.execute('PRAGMA foreign_keys=ON')
        self.state.db.execute('CREATE TABLE guard_parent(id INTEGER PRIMARY KEY)')
        self.state.db.execute("""CREATE TABLE guard_child(id INTEGER REFERENCES guard_parent(id)
            DEFERRABLE INITIALLY DEFERRED)""")
        self.state.db.execute("""CREATE TRIGGER fail_commit AFTER INSERT ON call_attempts
            BEGIN INSERT INTO guard_child VALUES(99); END""")
        with self.assertRaises(TaskFailure) as caught:
            execute(self.home, self.state, harness, job, 5, lock_fd=0, config={})
        self.assertEqual(caught.exception.code, 'local_io')
        harness.run.assert_not_called()
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM call_attempts').fetchone()[0], 0)
        self.assertEqual(self.snapshot()['used'], 0)

    def test_third_failure_and_budget_exhaustion_are_independent(self):
        self.configure(limit=3)
        harness = Mock()
        harness.run.side_effect = TaskFailure('process_exit', 'Synthetic failure.')
        for _ in range(3):
            self.task()
            with self.assertRaises(TaskFailure):
                self.tick(harness)
        self.assertEqual(self.snapshot()['blocked_reasons'], ['consecutive_failures', 'daily_budget'])
        self.task()
        after, out = self.tick()
        after.check.assert_not_called()
        self.assertIn('Blocked, not executed', out)
        with self.state.write_transaction():
            self.state.policy.resume(NOW)
        self.assertEqual(self.snapshot()['blocked_reasons'], ['daily_budget'])
        self.apply(limit=3, now=NOW + 86400)
        self.assertEqual(self.snapshot(NOW + 86400)['blocked_reasons'], [])

    def test_version_one_migration_does_not_invent_history_or_requeue(self):
        legacy = Path(self.temp) / 'legacy'
        initialize(legacy)
        with sqlite3.connect(legacy / "tasks/state.sqlite3") as db:
            db.executescript("""
                CREATE TABLE tasks(id INTEGER PRIMARY KEY,task TEXT NOT NULL,due REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',started REAL,finished REAL,result TEXT,
                    error TEXT,error_code TEXT,schedule_id INTEGER);
                CREATE TABLE schedules(id INTEGER PRIMARY KEY AUTOINCREMENT,task TEXT NOT NULL,
                    kind TEXT NOT NULL,spec TEXT NOT NULL,enabled INTEGER NOT NULL DEFAULT 1,
                    next_due REAL NOT NULL,last_enqueued REAL,created REAL NOT NULL,last_error TEXT);
                INSERT INTO schedules VALUES(7,'legacy','every','60',0,100,40,0,NULL);
                INSERT INTO tasks VALUES(1,'old failed',0,'failed',0,1,NULL,'old','context',7);
                INSERT INTO tasks VALUES(2,'old interrupted',0,'interrupted',0,1,NULL,'old','interrupted',7);
                INSERT INTO tasks VALUES(3,'old queued',0,'queued',NULL,NULL,NULL,NULL,NULL,7);
                PRAGMA user_version=1;
            """)
        state = State(legacy)
        try:
            self.assertEqual([state.status(i)['status'] for i in (1, 2, 3)], ['failed', 'interrupted', 'queued'])
            self.assertFalse(state.list_schedules()[0]['enabled'])
            self.assertEqual(state.policy.snapshot(NOW)['failure_count'], 0)
            self.assertEqual(state.list_schedules()[0]['failure_count'], 0)
            self.assertEqual(state.db.execute('SELECT count(*) FROM call_attempts').fetchone()[0], 0)
            self.assertEqual(state.db.execute('PRAGMA user_version').fetchone()[0], 7)
        finally:
            state.db.close()


class ProcessPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(self.temp) / 'home'
        initialize(self.home)
        self.config = self.home / 'config.toml'
        self.config.write_text('execution_enabled=true\ntimeout_seconds=5\n[policy]\ndaily_call_limit=1\n')
        self.state = State(self.home)
        self.addCleanup(self.state.db.close)

    def start(self, source, *args):
        process = subprocess.Popen([sys.executable, "-c", source, str(self.home), *map(str, args)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        def cleanup():
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)
        self.addCleanup(cleanup)
        return process

    def wait_for(self, condition):
        deadline = time.monotonic() + 5
        while not condition():
            if time.monotonic() > deadline:
                self.fail('Timed out waiting for local process handshake')
            time.sleep(0.01)

    def test_two_processes_cannot_reserve_the_last_slot_twice(self):
        keys = [self.state.enqueue('offline', time.time()) for _ in range(2)]
        for key in keys:
            self.state.db.execute("UPDATE tasks SET status='running' WHERE id=?", (key,))
        source = '''
import pathlib, sys, time
from vardnox.core.state import State
from vardnox.core.policy import PolicyConfig
home = pathlib.Path(sys.argv[1])
key = int(sys.argv[2])
state = State(home)
(home / ('ready-' + str(key))).touch()
while not (home / 'release').exists():
    time.sleep(0.01)
print(state.reserve_attempt(key, PolicyConfig(daily_call_limit=1)), flush=True)
state.db.close()
'''
        processes = [self.start(source, key) for key in keys]
        self.wait_for(lambda: all(((self.home / ('ready-' + str(key))).exists() for key in keys)))
        (self.home / 'release').touch()
        outcomes = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 0, stderr)
            outcomes.append(stdout.strip())
        self.assertEqual(sorted(outcomes), ['False', 'True'])
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM call_attempts').fetchone()[0], 1)
        self.assertEqual(self.state.db.execute('SELECT used FROM policy_days').fetchone()[0], 1)
        self.assertEqual(sorted((self.state.status(key)['status'] for key in keys)), ['queued', 'running'])

    def test_sigkill_after_charge_commit_before_entry_does_not_refund_or_replay(self):
        key = self.state.enqueue('charged but not launched', time.time())
        pending = self.state.enqueue('pending', time.time())
        source = '''
import contextlib, os, pathlib, signal, sys
from vardnox.core.state import State
from vardnox.core.scheduler import work
home = pathlib.Path(sys.argv[1])
original = State.write_transaction

@contextlib.contextmanager
def transaction(self):
    outer = not self.db.in_transaction
    with original(self):
        yield
    if outer and self.db.execute('SELECT 1 FROM call_attempts').fetchone():
        os.kill(os.getpid(), signal.SIGKILL)
State.write_transaction = transaction

class Local:

    def check(self):
        return 'offline'

    def run(self, *args, **kwargs):
        (home / 'entered').touch()
        return 'unexpected'
state = State(home)
work(home, state, lambda config: Local(), once=True)
'''
        process = self.start(source)
        process.communicate(timeout=5)
        self.assertEqual(process.returncode, -signal.SIGKILL)
        self.assertFalse((self.home / 'entered').exists())
        self.assertEqual(self.state.status(key)['status'], 'running')
        self.assertEqual(self.state.db.execute('SELECT used FROM policy_days').fetchone()[0], 1)
        harness = Mock()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            work(self.home, self.state, lambda config: harness, once=True)
        harness.check.assert_not_called()
        harness.run.assert_not_called()
        self.assertEqual(self.state.status(key)['status'], 'interrupted')
        self.assertEqual(self.state.status(pending)['status'], 'queued')
        self.assertEqual(self.state.db.execute('SELECT used FROM policy_days').fetchone()[0], 1)

    def test_limit_lowered_while_final_transaction_waits_for_writer(self):
        self.config.write_text(self.config.read_text().replace('limit=1', 'limit=2'))
        first = self.state.enqueue('first', time.time())
        job = self.state.claim(time.time())
        self.state.reserve_attempt(first, PolicyConfig(daily_call_limit=2))
        self.state.finish(first, 'succeeded', result='first')
        second = self.state.enqueue('second', time.time())
        source = '''
import pathlib, sys, time
from unittest.mock import patch
from vardnox.core.state import State
from vardnox.core.scheduler import work
home = pathlib.Path(sys.argv[1])
state = State(home)

def prepared(*args):
    (home / 'prepared').touch()
    while not (home / 'continue').exists():
        time.sleep(0.01)
    return 'offline prompt'

def trace(sql):
    if sql.startswith('BEGIN IMMEDIATE') and (home / 'prepared').exists():
        (home / 'waiting').touch()
state.db.set_trace_callback(trace)

class Local:

    def check(self):
        return 'offline'

    def run(self, *args, **kwargs):
        (home / 'entered').touch()
        return 'unexpected'
with patch('vardnox.core.supervisor.compose', side_effect=prepared):
    work(home, state, lambda config: Local(), once=True)
state.db.close()
'''
        process = self.start(source)
        self.wait_for(lambda: (self.home / 'prepared').exists())
        with self.state.write_transaction():
            (self.home / 'continue').touch()
            self.wait_for(lambda: (self.home / 'waiting').exists())
            self.config.write_text(self.config.read_text().replace('limit=2', 'limit=1'))
        stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertIn('Blocked, not executed', stdout)
        self.assertFalse((self.home / 'entered').exists())
        self.assertEqual(self.state.status(second)['status'], 'queued')
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM call_attempts').fetchone()[0], 1)
