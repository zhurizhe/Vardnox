"""Offline acceptance for management boundary, unified queries, leases, jobs and merge."""

from pathlib import Path
import json
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from test_dot_session import DOT
from vardnox import slack
from vardnox.core import outbox
from vardnox.core.governance import read_config
from vardnox.core.policy import Policy, utc_day
from vardnox.core.state import State
from vardnox.dot import (access, background, budget, jobs, management, merge, operations,
                         portable, session, store)
from vardnox.dot.tools import Toolbox
from vardnox.editions.app_server import NativeError, Reply
from vardnox.home import initialize


class RestrictedResearchTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        initialize(self.home)
        self.config = self.home / 'config.toml'
        self.config.write_text(DOT.replace('[dot]', '[dot]\npermissions = ["tasks", "schedules"]'))
        self.state = State(self.home)
        self.addCleanup(self.state.db.close)
        self.owner = store.owner_key(('A1', 'T1', 'U1', 'B1'), 'D1')

    def _request(self, text='do research'):
        ident = store.ingest(self.home, self.state, self.owner, 'thread:1', 'ev-' + str(time.time_ns()), text, thread_ts='1.1')
        self.state.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (ident,))
        box = Toolbox(self.home, self.state, self.owner, 'thread:1', inbox_id=ident, branch=1)
        return ident, box

    def test_research_connection_is_query_only_and_all_writes_use_management(self):
        ident, box = self._request()
        task = box.dispatch('vardnox_task_submit', {'task': 'collect facts'}, 'c')['after']['id']
        self.state.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (ident,))
        restricted = State(self.home, restricted=True)
        self.addCleanup(restricted.db.close)
        with self.assertRaises(sqlite3.OperationalError):
            restricted.db.execute("UPDATE tasks SET status='cancelled' WHERE id=?", (task,))
        with patch.object(background.native, 'open_server', side_effect=NativeError('harness_unavailable')):
            self.assertEqual(background.process_one(self.home, restricted), task)
        # Unavailable harness fails the run through management, still recorded.
        job = operations.task_record(self.state.db, task)
        self.assertEqual((job['status'], job['error_code']), ('failed', 'harness_unavailable'))
        runs = self.state.db.execute('SELECT * FROM dot_runs WHERE task_id=?', (task,)).fetchall()
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]['status'], 'failed')
        self.assertEqual(runs[0]['lease_until'], None)

    def test_restricted_harness_execution_reports_progress_and_never_writes_directly(self):
        ident, box = self._request()
        task = box.dispatch('vardnox_task_submit', {'task': 'report progress'}, 'c')['after']['id']
        self.state.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (ident,))
        restricted = State(self.home, restricted=True)
        self.addCleanup(restricted.db.close)
        calls = []

        class Server:
            def close(self): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def turn(self, text, thread, specs, instructions, dispatch, timeout, **cb):
                calls.append(text)
                cb['on_start']('t', 'turn')
                self.result = dispatch('vardnox_progress', {'text': 'halfway'}, 'p1')
                for name in ('vardnox_task_submit', 'vardnox_schedule_create', 'vardnox_receipts'):
                    try:
                        dispatch(name, {}, 'denied')
                    except ValueError:
                        continue
                    raise AssertionError(name + ' should be refused for research')
                return Reply('t', 'turn', 'final answer')

        with patch.object(background.native, 'open_server', side_effect=lambda *a, **k: Server()):
            self.assertEqual(background.process_one(self.home, restricted), task)
        job = operations.task_record(self.state.db, task)
        self.assertEqual(job['status'], 'succeeded')
        self.assertEqual(job['result'], 'final answer')
        run = self.state.db.execute('SELECT * FROM dot_runs WHERE task_id=?', (task,)).fetchone()
        self.assertEqual(run['progress'], 'halfway')
        self.assertEqual(run['status'], 'succeeded')
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM call_attempts WHERE task_id=?', (task,)).fetchone()[0], 1)

    def test_stale_lease_generation_and_manager_methods(self):
        ident, box = self._request()
        task = box.dispatch('vardnox_task_submit', {'task': 'leased work'}, 'c')['after']['id']
        self.state.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (ident,))
        manager = management.Management(self.home, self.state)
        claimed = manager.claim(read_config(self.home))
        self.assertEqual(claimed['job']['id'], task)
        run = claimed['run']
        self.assertEqual(run['lease_gen'], 1)
        # Effect ledger is idempotent per business key and refuses parameter changes.
        now = run['lease_until'] - 1
        first = manager.begin_effect(run, 'task:1:notify', 'digest-a', 'send once', now=now)
        self.assertEqual(first['status'], 'intended')
        same = manager.begin_effect(run, 'task:1:notify', 'digest-a', 'send once', now=now)
        self.assertEqual(same['status'], 'intended')
        with self.assertRaises(ValueError):
            manager.begin_effect(run, 'task:1:notify', 'digest-b', 'changed', now=now)
        manager.complete_effect(run, 'task:1:notify', 'digest-a', 'receipt-1', now=now)
        again = manager.begin_effect(run, 'task:1:notify', 'digest-a', 'send once', now=now)
        self.assertEqual(again['status'], 'done')
        # Wrong generation and expired leases block further writing.
        with self.assertRaises(management.LeaseError) as ctx2:
            manager.verify(run['id'], 99, task, now=run['lease_until'] - 1)
        self.assertEqual(ctx2.exception.code, 'stale_executor')
        with self.assertRaises(management.LeaseError) as ctx:
            manager.verify(run['id'], run['lease_gen'], task, now=run['lease_until'] + 10)
        self.assertEqual(ctx.exception.code, 'lease_expired')
        # An expired run is not automatically re-claimed or reassigned.
        self.assertIsNone(manager.claim(read_config(self.home)))


class TaskLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        initialize(self.home)
        self.config = self.home / 'config.toml'
        self.text = DOT.replace('[dot]', '[dot]\npermissions = ["tasks", "schedules"]')
        self.config.write_text(self.text)
        self.state = State(self.home)
        self.addCleanup(self.state.db.close)
        self.owner = store.owner_key(('A1', 'T1', 'U1', 'B1'), 'D1')
        self.counter = 0

    def request(self, scope='main', owner=None):
        self.counter += 1
        ident = store.ingest(self.home, self.state, owner or self.owner, scope, str(self.counter), 'explicit', thread_ts='1.1')
        self.state.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (ident,))
        return ident, Toolbox(self.home, self.state, owner or self.owner, scope, inbox_id=ident, branch=1)

    def call(self, name, args, scope='main'):
        ident, box = self.request(scope)
        try:
            return box.dispatch(name, args, 'call-' + str(self.counter))
        finally:
            self.state.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (ident,))

    def job(self, ident):
        return operations.task_record(self.state.db, ident)

    def test_priority_claim_order_and_no_early_claim(self):
        now = time.time()
        low = self.call('vardnox_task_submit', {'task': 'low', 'due': now - 30, 'priority': 'low'})['after']['id']
        normal = self.call('vardnox_task_submit', {'task': 'normal', 'due': now - 30})['after']['id']
        high = self.call('vardnox_task_submit', {'task': 'high', 'due': now - 10, 'priority': 'high'})['after']['id']
        future = self.call('vardnox_task_submit', {'task': 'future', 'due': now + 3600, 'priority': 'high'})['after']['id']
        manager = management.Management(self.home, self.state)
        seen = []
        for _ in range(3):
            with patch.object(background.native, 'open_server') as app:
                pass
            claimed = manager.claim(read_config(self.home))
            seen.append(claimed['job']['id'])
            with self.state.write_transaction():
                # Finish through the real management transition so the next claim is allowed.
                state = manager.verify(claimed['run']['id'], claimed['run']['lease_gen'], claimed['job']['id'])
                manager.finish(claimed['run'], 'succeeded', 'done', None)
        self.assertEqual(seen, [high, normal, low])
        self.assertEqual(self.job(future)['status'], 'queued')

    def test_modify_priority_pause_resume_cancel_with_versions(self):
        task = self.call('vardnox_task_submit', {'task': 'first target', 'priority': 'normal'})['after']
        modified = self.call('vardnox_task_update', {'id': task['id'], 'version': 1, 'action': 'modify',
                                                     'task': 'second target', 'priority': 'high',
                                                     'due': 1893456000.0})['after']
        self.assertEqual((modified['task'], modified['priority'], modified['version']), ('second target', 'high', 2))
        with self.assertRaisesRegex(ValueError, 'version_conflict'):
            self.call('vardnox_task_update', {'id': task['id'], 'version': 1, 'action': 'priority', 'priority': 'low'})
        paused = self.call('vardnox_task_update', {'id': task['id'], 'version': 2, 'action': 'pause'})['after']
        self.assertEqual(paused['status'], 'paused')
        self.assertIsNone(management.Management(self.home, self.state).claim(read_config(self.home)))
        resumed = self.call('vardnox_task_update', {'id': task['id'], 'version': 3, 'action': 'resume'})['after']
        self.assertEqual((resumed['id'], resumed['status'], resumed['version']), (task['id'], 'queued', 4))
        cancelled = self.call('vardnox_task_update', {'id': task['id'], 'version': 4, 'action': 'cancel'})['after']
        self.assertEqual(cancelled['status'], 'cancelled')
        with self.assertRaisesRegex(ValueError, 'task_ended'):
            self.call('vardnox_task_update', {'id': task['id'], 'version': 5, 'action': 'pause'})

    def test_defined_future_object_does_not_change_without_id(self):
        first = self.call('vardnox_task_submit', {'task': 'same name'})['after']['id']
        second = self.call('vardnox_task_submit', {'task': 'same name'})['after']['id']
        changed = self.call('vardnox_task_update', {'id': second, 'version': 1, 'action': 'priority', 'priority': 'high'})['after']
        self.assertEqual((changed['id'], changed['priority']), (second, 'high'))
        self.assertEqual(self.job(first)['priority'], 'normal')

    def test_pause_running_requires_verified_stop_and_resumes_with_checkpoint(self):
        task = self.call('vardnox_task_submit', {'task': 'long step'})['after']['id']
        manager = management.Management(self.home, self.state)
        claimed = manager.claim(read_config(self.home))
        self.assertEqual(claimed['job']['id'], task)
        manager.begin_execution(claimed['run'], claimed['job'], read_config(self.home))
        ident, box = self.request()
        resp = box.dispatch('vardnox_task_update', {'id': task, 'version': 1, 'action': 'pause'}, 'p1')
        self.assertEqual(resp['after']['status'], 'running')
        self.assertTrue(resp['after']['pause_requested'])
        self.state.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (ident,))
        # Request alone is not a stopped state until the worker returns a checkpoint.
        self.assertEqual(self.job(task)['status'], 'running')
        result = manager.pause_stop(claimed['run'], closed=True, checkpoint='{"step": 1}')
        self.assertEqual(result['status'], 'paused')
        paused = self.job(task)
        self.assertEqual((paused['status'], paused['paused_from'], paused['pause_requested']),
                         ('paused', 'running', 0))
        run = self.state.db.execute('SELECT * FROM dot_runs WHERE task_id=?', (task,)).fetchone()
        self.assertEqual((run['status'], run['checkpoint']), ('paused', '{"step": 1}'))
        self.assertEqual(self.state.db.execute('SELECT outcome FROM call_attempts WHERE task_id=?', (task,)).fetchone()[0], 'paused')
        self.assertIsNone(manager.claim(read_config(self.home)))
        resumed = self.call('vardnox_task_update', {'id': task, 'version': paused['version'], 'action': 'resume'})['after']
        self.assertEqual((resumed['id'], resumed['status']), (task, 'queued'))
        seen = []

        class ResumeServer:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def close(self): pass
            def turn(self, text, thread, specs, instructions, dispatch, timeout, **cb):
                seen.append((text, 'checkpoint' in instructions, 'step' in instructions))
                cb['on_start']('th2', 'tu2')
                return Reply('th2', 'tu2', 'resumed result')

        with patch.object(background.native, 'open_server', side_effect=lambda *a, **k: ResumeServer()):
            self.assertEqual(background.process_one(self.home, self.state), task)
        done = self.job(task)
        self.assertEqual(done['status'], 'succeeded')
        self.assertEqual(done['result'], 'resumed result')
        self.assertEqual(seen[0][1:], (True, True))
        runs = self.state.db.execute('SELECT status,lease_gen,attempt_no FROM dot_runs WHERE task_id=? ORDER BY id', (task,)).fetchall()
        self.assertEqual([tuple(r) for r in runs], [('succeeded', 2, 1)])
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM call_attempts WHERE task_id=?', (task,)).fetchone()[0], 2)

    def test_pause_without_checkpoint_reports_needs_review(self):
        task = self.call('vardnox_task_submit', {'task': 'unsafe pause'})['after']['id']
        manager = management.Management(self.home, self.state)
        claimed = manager.claim(read_config(self.home))
        result = manager.pause_stop(claimed['run'], closed=True, checkpoint=None)
        self.assertEqual(result['status'], 'needs_review')
        self.assertEqual(self.job(task)['status'], 'needs_review')
        self.assertEqual(self.state.db.execute('SELECT status FROM dot_runs WHERE task_id=?', (task,)).fetchone()[0], 'needs_review')
        self.assertIsNone(manager.claim(read_config(self.home)))


class UnifiedQueryTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        initialize(self.home)
        self.config = self.home / 'config.toml'
        self.config.write_text(DOT.replace('[dot]', '[dot]\npermissions = ["tasks", "schedules"]'))
        self.state = State(self.home)
        self.addCleanup(self.state.db.close)
        slack._prepare(self.state)
        self.owner = store.owner_key(('A1', 'T1', 'U1', 'B1'), 'D1')
        self.other_channel = store.owner_key(('A1', 'T1', 'U1', 'B1'), 'D2')
        self.other_user = store.owner_key(('A1', 'T1', 'U2', 'B1'), 'D3')

    def submit(self, owner, scope, text, **extra):
        if owner != self.owner:
            # Unauthorised identities are seeded directly to test leakage only.
            with self.state.write_transaction():
                ident = self.state.db.execute("INSERT INTO tasks(task,due,queue_role) VALUES(?,0,'research')",
                                              (text,)).lastrowid
                self.state.db.execute("INSERT INTO dot_owners VALUES('task',?,?,?)", (ident, owner, scope))
                return ident
        ident = store.ingest(self.home, self.state, owner, scope, 'ev-' + str(time.time_ns()), text, thread_ts='1.1')
        self.state.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (ident,))
        box = Toolbox(self.home, self.state, owner, scope, inbox_id=ident, branch=1)
        result = box.dispatch('vardnox_task_submit', {'task': text, **extra}, 'c')
        self.state.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (ident,))
        return result['after']['id']

    def test_pagination_exact_lookup_and_authorization_boundaries(self):
        thread_ids = [self.submit(self.owner, 'thread:101.1', f'thread task {i}') for i in range(22)]
        main_ids = [self.submit(self.owner, 'main', f'main task {i}') for i in range(4)]
        other_id = self.submit(self.other_user, 'main', 'private other user')
        foreign = self.submit(store.owner_key(('A1', 'T1', 'U1', 'B9'), 'D1'), 'main', 'other bot')
        # Thread scope sees only its own objects.
        thread_box = Toolbox(self.home, self.state, self.owner, 'thread:101.1')
        self.assertEqual(len(thread_box.dispatch('vardnox_tasks', {'limit': 50}, 'r')['tasks']), 22)
        thread_ids_set = {r['id'] for r in thread_box.dispatch('vardnox_tasks', {'limit': 50}, 'r')['tasks']}
        self.assertEqual(thread_ids_set, set(thread_ids))
        # Management DM sees the whole subject (both channels / scopes), paginates.
        box = Toolbox(self.home, self.state, self.owner, 'main')
        first = box.dispatch('vardnox_tasks', {}, 'r1')
        self.assertEqual(len(first['tasks']), 20)
        self.assertIsNotNone(first['next_cursor'])
        second = box.dispatch('vardnox_tasks', {'cursor': first['next_cursor'], 'limit': 50}, 'r2')
        ids = {r['id'] for r in first['tasks']} | {r['id'] for r in second['tasks']}
        self.assertEqual(ids, set(thread_ids) | set(main_ids))
        self.assertNotIn(other_id, ids)
        self.assertNotIn(foreign, ids)
        # Exact lookup reaches the oldest thread task beyond page one.
        oldest = min(thread_ids)
        exact = box.dispatch('vardnox_tasks', {'id': oldest}, 'r3')
        self.assertEqual(exact['tasks'][0]['id'], oldest)
        self.assertEqual(box.dispatch('vardnox_tasks', {'id': other_id}, 'r4')['tasks'], [])
        self.assertEqual(box.dispatch('vardnox_tasks', {'id': foreign}, 'r4b')['tasks'], [])
        # Filtering and keyword.
        filtered = box.dispatch('vardnox_tasks', {'keyword': 'thread task 1', 'limit': 50}, 'r5')
        self.assertTrue(all('thread task 1' in r['task'] for r in filtered['tasks']))
        # Another DM channel of same identity sees subject tasks as management surface too.
        other_channel = Toolbox(self.home, self.state, self.other_channel, 'main')
        self.assertIn(oldest, {r['id'] for r in other_channel.dispatch('vardnox_tasks', {'limit': 50}, 'r6')['tasks']})
        # Different identity never sees them (tools reject unauthorised callers;
        # even direct handler filtering only returns its own object).
        with self.assertRaises(ValueError):
            Toolbox(self.home, self.state, self.other_user, 'main').dispatch('vardnox_tasks', {'limit': 50}, 'r7')
        other_rows = Toolbox(self.home, self.state, self.other_user, 'main').tasks(limit=50)['tasks']
        self.assertEqual([r['id'] for r in other_rows], [other_id])
        # Read queries change none of tasks/deliveries counts.
        before = self.state.db.execute('SELECT count(*) FROM tasks').fetchone()[0]
        box.dispatch('vardnox_tasks', {'limit': 50}, 'r8')
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM tasks').fetchone()[0], before)

    def test_schedule_exact_lookup_beyond_page_and_read_only_legacy(self):
        ids = [self.submit(self.owner, 'main', f'x{i}') for i in range(0, 1)]
        created = []
        ident = store.ingest(self.home, self.state, self.owner, 'main', 'ev-sched', 'sched', thread_ts='1.1')
        self.state.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (ident,))
        box = Toolbox(self.home, self.state, self.owner, 'main', inbox_id=ident, branch=1)
        for i in range(22):
            created.append(box.dispatch('vardnox_schedule_create', {
                'task': f'schedule {i}', 'kind': 'cron', 'spec': '0 9 * * *', 'timezone': 'UTC'}, 's' + str(i))['after']['id'])
        self.state.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (ident,))
        old = min(created)
        records = box.dispatch('vardnox_schedules', {'id': old}, 'q')
        self.assertEqual([r['id'] for r in records['schedules']], [old])
        page = box.dispatch('vardnox_schedules', {'limit': 5}, 'p1')
        self.assertEqual(len(page['schedules']), 5)
        self.assertIsNotNone(page['next_cursor'])
        rest = box.dispatch('vardnox_schedules', {'limit': 50, 'cursor': page['next_cursor']}, 'p2')
        self.assertEqual(len({r['id'] for r in page['schedules']} | {r['id'] for r in rest['schedules']}), 22)
        # Other thread sees nothing and cannot mutate.
        other = Toolbox(self.home, self.state, self.owner, 'thread:elsewhere')
        self.assertEqual(other.dispatch('vardnox_schedules', {}, 'q2')['schedules'], [])

    def test_unified_usage_marks_unknown_upstream_and_pure_script(self):
        task = self.submit(self.owner, 'main', 'model task')
        manager = management.Management(self.home, self.state)
        claimed = manager.claim(read_config(self.home))
        manager.begin_execution(claimed['run'], claimed['job'], read_config(self.home))
        manager.finish(claimed['run'], 'succeeded', 'ok', None)
        box = Toolbox(self.home, self.state, self.owner, 'main')
        usage = box.dispatch('vardnox_usage', {'task_id': task}, 'u')
        self.assertEqual(usage['local_attempts'][0]['task_id'], task)
        self.assertEqual(usage['upstream'], 'UNKNOWN')
        self.assertEqual(usage['provider_balance'], 'UNKNOWN')
        ident = self.state.db.execute('SELECT origin_inbox FROM dot_task_meta WHERE task_id=?', (task,)).fetchone()[0]
        usage2 = box.dispatch('vardnox_usage', {'inbox': ident}, 'u2')
        self.assertIsInstance(usage2['local_attempts'], list)
        other = Toolbox(self.home, self.state, self.other_user, 'main')
        with self.assertRaises(ValueError):
            other.usage(task_id=task)
        # Pure script task without attempts reports zero model calls, not UNKNOWN.
        restricted = State(self.home, restricted=True)
        self.addCleanup(restricted.db.close)
        script_task = self.submit(self.owner, 'main', 'pure script')
        self.state.db.execute("UPDATE dot_task_meta SET execution_mode='script',script_version='v1' WHERE task_id=?", (script_task,))
        # Run with an executor that returns a constant without a model call.
        with patch.object(background.native, 'open_server', side_effect=AssertionError('no model')):
            self.assertEqual(background.process_one(self.home, self.state,
                executors={'script': lambda ctx: 'computed'}), script_task)
        pure = box.dispatch('vardnox_usage', {'task_id': script_task}, 'u4')
        self.assertEqual(pure['upstream']['requests'], 0)
        self.assertEqual(pure['reservations'], 0)


if __name__ == '__main__':
    unittest.main()


class ScheduleCalendarTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        initialize(self.home)
        self.config = self.home / 'config.toml'
        self.config.write_text('execution_enabled = true\n[dot]\nenabled=true\npermissions=["tasks","schedules"]\n')
        self.state = State(self.home)
        self.addCleanup(self.state.db.close)
        self.owner = store.owner_key(('local',) * 4, 'local')
        self.counter = 0

    def call(self, name, args):
        self.counter += 1
        ident = store.local_input(self.home, self.state, 'instruction ' + str(self.counter))
        self.state.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (ident,))
        box = Toolbox(self.home, self.state, self.owner, 'main', inbox_id=ident, branch=1)
        try:
            return box.dispatch(name, args, 'c' + str(self.counter))
        finally:
            self.state.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (ident,))

    @staticmethod
    def utc(value):
        from datetime import datetime, timezone
        return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp()

    def test_local_due_resolves_original_window_and_reports_both(self):
        now = self.utc('2030-01-01T04:00:00')  # 12:00 Shanghai
        with patch.object(operations.time, 'time', return_value=now):
            rule = self.call('vardnox_schedule_create', dict(task='日报', kind='cron', spec='0 10 * * *',
                                                             timezone='Asia/Shanghai'))['after']
            moved = self.call('vardnox_schedule_exception', dict(
                id=rule['id'], version=1, action='move', local_due='2030-01-03T10:00:00',
                local_time='2030-01-03T11:00:00'))
        self.assertEqual(moved['original_due'], self.utc('2030-01-03T02:00:00'))
        self.assertEqual(moved['replacement_due'], self.utc('2030-01-03T03:00:00'))
        self.assertEqual(moved['original_local'], '2030-01-03T10:00:00')
        self.assertEqual(moved['replacement_local'], '2030-01-03T11:00:00')
        created = {}
        for stamp in ('2030-01-02T02:00:00', '2030-01-03T02:00:00', '2030-01-03T03:00:00', '2030-01-04T02:00:00'):
            ids = operations.materialize(self.home, self.state, self.utc(stamp))
            created[stamp] = ids
            for ident in ids:
                self.state.db.execute("UPDATE tasks SET status='completed' WHERE id=?", (ident,))
        self.assertEqual((len(created['2030-01-02T02:00:00']), len(created['2030-01-03T02:00:00']),
                          len(created['2030-01-03T03:00:00']), len(created['2030-01-04T02:00:00'])), (1, 0, 1, 1))
        windows = self.state.db.execute('SELECT original_due,due FROM dot_schedule_windows ORDER BY original_due').fetchall()
        self.assertEqual([tuple(w) for w in windows], [
            (self.utc('2030-01-02T02:00:00'), self.utc('2030-01-02T02:00:00')),
            (self.utc('2030-01-03T02:00:00'), self.utc('2030-01-03T03:00:00')),
            (self.utc('2030-01-04T02:00:00'), self.utc('2030-01-04T02:00:00')),
        ])
        with self.assertRaisesRegex(ValueError, 'not_original_window'):
            self.call('vardnox_schedule_exception', dict(id=rule['id'], version=moved['after']['version'],
                action='skip', local_due='2030-01-03T10:30:00'))
        with self.assertRaisesRegex(ValueError, 'original_due_mismatch'):
            self.call('vardnox_schedule_exception', dict(id=rule['id'], version=moved['after']['version'],
                action='skip', local_due='2030-01-03T10:00:00', original_due=self.utc('2030-01-04T02:00:00')))

    def test_dst_gap_preserves_due_window_and_reports_later_gap_without_shifting(self):
        start = self.utc('2030-03-09T00:00:00')
        with patch.object(operations.time, 'time', return_value=start):
            rule = self.call('vardnox_schedule_create', dict(task='纽约采集', kind='cron', spec='30 2 * * *',
                                                             timezone='America/New_York', start_after=start))['after']
        self.assertEqual(rule['next_due'], self.utc('2030-03-09T07:30:00'))
        created = operations.materialize(self.home, self.state, self.utc('2030-03-09T07:30:00'))
        self.assertEqual(len(created), 1)
        paused = operations.schedule_record(self.state.db, rule['id'])
        self.assertEqual((paused['status'], paused['enabled'], paused['last_error']),
                         ('paused', 0, 'nonexistent_local_time'))
        windows = self.state.db.execute('SELECT original_due,status FROM dot_schedule_windows').fetchall()
        self.assertEqual([tuple(w) for w in windows], [(self.utc('2030-03-09T07:30:00'), 'queued')])
        self.assertEqual(operations.materialize(self.home, self.state, self.utc('2030-03-10T12:00:00')), [])
        with patch.object(operations.time, 'time', return_value=self.utc('2030-03-10T12:00:00')):
            resumed = self.call('vardnox_schedule_update', dict(id=rule['id'], version=paused['version'], action='resume'))
        # 2030-03-10 02:30 is nonexistent; the next real window is 2030-03-11 02:30 EDT.
        self.assertEqual(resumed['after']['next_due'], self.utc('2030-03-11T06:30:00'))


class ExternalJobTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        initialize(self.home)
        self.owner = store.owner_key(('A1', 'T1', 'U1', 'B1'), 'D1')
        other_owner = store.owner_key(('A1', 'T1', 'U2', 'B1'), 'D2')
        config = (
            'execution_enabled = true\ntimeout_seconds = 30\n'
            '[dot]\nenabled = true\nmodel = "gpt-5"\nbase_url = "http://127.0.0.1:9999/v1"\n'
            'billing = "local"\npermissions = ["tasks", "jobs"]\nexternal_jobs = [\n'
            f' {{key="collector", host="host1", scope="user", unit="vardnox-collector.timer", unit_kind="timer", owner=\'{self.owner}\', actions=["pause_future","resume_future"]}},\n'
            f' {{key="backup", host="host1", scope="user", unit="backup.service", unit_kind="service", owner=\'{self.owner}\', actions=[]}},\n'
            f' {{key="foreign", host="host1", scope="user", unit="foreign.timer", unit_kind="timer", owner=\'{other_owner}\', actions=["pause_future"]}}\n]\n'
            '[harness]\nname = "codex"\nexecutable = "codex"\n'
            '[policy]\ndaily_call_limit = 20\n'
            '[slack]\nenabled = true\napp_id = "A1"\nteam_id = "T1"\nuser_id = "U1"\nchannel_ids = ["C1"]\n')
        self.config = self.home / 'config.toml'
        self.config.write_text(config)
        self.state = State(self.home)
        self.addCleanup(self.state.db.close)
        self.calls = []
        self.units = {
            'vardnox-collector.timer': {'Id': 'vardnox-collector.timer', 'ActiveState': 'active', 'SubState': 'waiting',
                                        'UnitFileState': 'enabled', 'NextElapseUSecRealtime': 'Sun 2030-01-05 01:00:00 UTC',
                                        'LastTriggerUSec': 'Sat 2030-01-04 01:00:00 UTC'},
            'backup.service': {'Id': 'backup.service', 'ActiveState': 'inactive', 'SubState': 'dead', 'MainPID': '0',
                               'ExecMainStartTimestamp': 'Sat 2030-01-04 02:00:00 UTC', 'ExecMainStatus': '1',
                               'Result': 'exit-code', 'ActiveEnterTimestamp': ''},
        }

    def fake(self, argv):
        self.calls.append(list(argv))
        args = list(argv)
        if args and args[0] == '--user':
            args = args[1:]
        if args and args[0] == 'show':
            unit = args[1]
            if unit not in self.units:
                return __import__('subprocess').CompletedProcess(argv, 1, '', 'Unit not found')
            return __import__('subprocess').CompletedProcess(argv, 0, '\n'.join(f'{k}={v}' for k, v in self.units[unit].items()), '')
        if args and args[0] in ('stop', 'start'):
            unit = args[1]
            if self.units.get(unit, {}).get('timeout'):
                return __import__('subprocess').CompletedProcess(argv, 124, '', 'timeout')
            self.units[unit]['ActiveState'] = 'inactive' if args[0] == 'stop' else 'active'
            return __import__('subprocess').CompletedProcess(argv, 0, '', '')
        return __import__('subprocess').CompletedProcess(argv, 2, '', 'bad')

    def box(self, ident_text='go'):
        ident = store.ingest(self.home, self.state, self.owner, 'main', 'ev-' + str(time.time_ns()), ident_text, thread_ts='1.1')
        self.state.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (ident,))
        return ident, Toolbox(self.home, self.state, self.owner, 'main', inbox_id=ident, branch=1)

    def test_registry_visibility_and_observation(self):
        ident, box = self.box()
        with patch.object(jobs, 'systemctl', side_effect=self.fake):
            listing = box.dispatch('vardnox_jobs', {}, 'r1')
        keys = {j['job_key']: j for j in listing['jobs']}
        self.assertEqual(set(keys), {'collector', 'backup'})
        self.assertEqual(keys['collector']['allowed_actions'], ['pause_future', 'resume_future'])
        self.assertEqual(keys['collector']['observation']['next_trigger'], 'Sun 2030-01-05 01:00:00 UTC')
        self.assertTrue(keys['collector']['observation']['timer_enabled'])
        self.assertEqual(keys['backup']['allowed_actions'], [])
        self.assertEqual(keys['backup']['observation']['exec_main_status'], 1)
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)
        # A malformed registry entry fails closed.
        self.config.write_text(self.config.read_text().replace('vardnox-collector.timer', '/bin/rm.timer'))
        with self.assertRaisesRegex(ValueError, 'invalid_external_job_unit'):
            jobs.sync(self.home, self.state)
        # Restore and make control unavailable: observation is reported as stale/unavailable.
        self.config.write_text(self.config.read_text().replace('/bin/rm.timer', 'vardnox-collector.timer'))
        with patch.object(jobs, 'systemctl', return_value=__import__('subprocess').CompletedProcess([], 1, '', 'offline')):
            degraded = box.dispatch('vardnox_jobs', {}, 'r2')
        self.assertTrue(all(j['observation']['status'] == 'unavailable' and j['observation']['stale'] for j in degraded['jobs']))
        self.state.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (ident,))

    def test_allowlisted_actions_idempotency_refusals_and_timeout(self):
        ident, box = self.box()
        with patch.object(jobs, 'systemctl', side_effect=self.fake):
            listed = box.dispatch('vardnox_jobs', {}, 'r')
            version = {j['job_key']: j['version'] for j in listed['jobs']}['collector']
            first = box.dispatch('vardnox_job_action', {'job_key': 'collector', 'version': version,
                                                        'action': 'pause_future'}, 'act-1')
            self.assertEqual((first['state'], first['changed'], first['after']['active_state']), ('applied', True, 'inactive'))
            self.assertIn(['--user', 'stop', 'vardnox-collector.timer'], self.calls)
            self.assertEqual(self.calls.count(['--user', 'stop', 'vardnox-collector.timer']), 1)
            # Re-sending the same call id returns the same receipt without another system call.
            count = len(self.calls)
            again = box.dispatch('vardnox_job_action', {'job_key': 'collector', 'version': version,
                                                        'action': 'pause_future'}, 'act-1')
            self.assertEqual(first, again)
            self.assertEqual(len(self.calls), count)
            # Arbitrary arguments, unregistered actions and stale versions are refused before any effect.
            for bad, error in (({'job_key': 'collector', 'version': version, 'action': 'pause_future', 'unit': 'x.timer'}, 'invalid_arguments'),
                               ({'job_key': 'backup', 'version': version, 'action': 'resume_future'}, 'action_not_allowed'),
                               ({'job_key': 'collector', 'version': 99, 'action': 'pause_future'}, 'version_conflict'),
                               ({'job_key': 'foreign', 'version': version, 'action': 'pause_future'}, 'object_not_visible')):
                with self.assertRaisesRegex(ValueError, error):
                    box.dispatch('vardnox_job_action', bad, 'bad-' + error)
            self.assertEqual(len(self.calls), count)
            # Timeout is recorded as unconfirmed, never as applied (new request/inbox).
            self.units['vardnox-collector.timer']['timeout'] = True
            self.units['vardnox-collector.timer']['ActiveState'] = 'active'
            ident2, box2 = self.box('retry')
            version2 = {j['job_key']: j['version'] for j in box2.dispatch('vardnox_jobs', {}, 'r2')['jobs']}['collector']
            timeout = box2.dispatch('vardnox_job_action', {'job_key': 'collector', 'version': version2,
                                                           'action': 'pause_future'}, 'act-timeout')
            self.assertEqual((timeout['state'], timeout['changed']), ('unconfirmed', False))
            self.state.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (ident2,))
        self.state.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (ident,))


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def legacy_home(self, name):
        home = self.root / name
        initialize(home)
        state = State(home)
        return home, state

    def chat_home(self, name):
        home = self.root / name
        initialize(home)
        (home / 'config.toml').write_text('execution_enabled = true\n[dot]\nenabled=true\npermissions=[]\n')
        state = State(home)
        return home, state

    def test_merge_overlaps_independent_ids_conflicts_ledgers_and_idempotency(self):
        live, ls = self.legacy_home('v7-live')
        t1 = ls.enqueue('legacy task', 100)
        schedule = ls.add_schedule('legacy rule', 'cron', '0 9 * * *', 1893456000)
        ls.db.execute("INSERT INTO call_attempts(task_id,day,charged_at,outcome) VALUES(?,?,?,?)", (t1, '2030-01-01', 1, 'legacy'))
        with ls.write_transaction():
            ls.policy.charge_day('2030-01-02'); ls.policy.charge_day('2030-01-02')
        ls.db.execute("""INSERT INTO approvals(task_id,channel,user_id,candidate_alias,candidate_fingerprint,reason,
            context_scope,fee_info,created_at,expires_at) VALUES(?,'Dold','u','cand','fp','paid','main','unknown',1,9999999999)""", (t1,))
        delivery = outbox.create_delivery(ls.db, task_id=t1, event_id='old-ev', binding=('a','t','u','b'),
                                          channel='Dold', thread_ts='t', category='terminal', payload='old', now=1)
        # Earlier overlapping snapshot of the same origin.
        snap = self.root / 'v7-snapshot.sqlite3'
        ls.db.commit() if ls.db.in_transaction else None
        src = sqlite3.connect(live / 'tasks/state.sqlite3')
        dst = sqlite3.connect(snap)
        src.backup(dst); src.close(); dst.close()
        t2 = ls.enqueue('later task', 200)
        ls.db.close()
        chat, cs = self.chat_home('chat')
        cs.db.execute("INSERT INTO tasks(id,task,due,status,queue_role) VALUES(1,'independent same id',500,'queued','research')")
        cs.db.execute("INSERT INTO dot_task_meta(task_id,origin_inbox) VALUES(1,1)")
        cs.db.execute("INSERT INTO schedules(id,task,kind,spec,next_due,created,queue_role) VALUES(1,'chat rule','cron','0 10 * * *',1893456000,1,'research')")
        cs.db.execute("INSERT INTO dot_schedule_meta(schedule_id,timezone,origin_inbox) VALUES(1,'UTC',1)")
        with cs.write_transaction():
            cs.policy.charge_day('2030-01-02')
            for _ in range(4):
                cs.policy.charge_day('2030-01-02')
        cs.db.close()

        dest = self.root / 'merged'
        sources = [
            {'label': 'v7-live', 'origin': 'legacy', 'home': live},
            {'label': 'v7-snap', 'origin': 'legacy', 'database': snap},
            {'label': 'chat', 'origin': 'chat', 'home': chat},
        ]
        report = merge.merge(sources, dest)
        self.assertEqual(report['conflicts'], [])
        self.assertEqual(len(report['sources']), 3)
        with sqlite3.connect(dest / 'tasks/state.sqlite3') as db:
            db.row_factory = sqlite3.Row
            tasks = db.execute('SELECT * FROM tasks ORDER BY id').fetchall()
            self.assertEqual(len(tasks), 3)
            texts = sorted(r['task'] for r in tasks)
            self.assertEqual(texts, ['independent same id', 'later task', 'legacy task'])
            self.assertTrue(all(r['status'] == 'needs_review' for r in tasks))
            self.assertIn(t1, [r[0] for r in db.execute("SELECT old_id FROM dot_source_map WHERE source='v7-live' AND kind='tasks'")])
            # Both schedule id=1 sources kept with distinct new IDs and paused.
            schedules = db.execute('SELECT id,task,enabled FROM schedules ORDER BY id').fetchall()
            self.assertEqual(len(schedules), 2)
            self.assertEqual({r['task'] for r in schedules}, {'legacy rule', 'chat rule'})
            self.assertTrue(all(r['enabled'] == 0 for r in schedules))
            self.assertTrue(all(r['status'] == 'paused' for r in db.execute('SELECT status FROM dot_schedule_meta')))
            self.assertEqual(db.execute('SELECT status FROM approvals').fetchone()[0], 'expired')
            self.assertEqual(db.execute('SELECT state FROM deliveries').fetchone()[0], 'unconfirmed')
            # Ledgers recorded per source and not added together.
            self.assertEqual(db.execute("SELECT used FROM policy_days WHERE day='2030-01-02'").fetchone()[0], 5)
            ledger = dict(report['ledger']['research']['2030-01-02'])
            self.assertEqual(ledger, {'v7-live': 2, 'v7-snap': 2, 'chat': 5})
            self.assertEqual(report['ledger']['selected']['research']['2030-01-02'], 5)
            # Legacy records are immutable, source untouched.
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'read-only'):
                db.execute('UPDATE tasks SET status="queued"')
        self.assertEqual(sqlite3.connect(snap).execute('SELECT count(*) FROM tasks').fetchone()[0], 1)
        # Second merge with identical sources is idempotent.
        second = merge.merge(sources, dest)
        with sqlite3.connect(dest / 'tasks/state.sqlite3') as db:
            self.assertEqual(db.execute('SELECT count(*) FROM tasks').fetchone()[0], 3)
            self.assertEqual(db.execute('SELECT count(*) FROM schedules').fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM policy_days WHERE day='2030-01-02'").fetchone()[0], 1)
        # Same origin with diverged content is a conflict, never an overwrite.
        cs2 = sqlite3.connect(chat / 'tasks/state.sqlite3')
        cs2.execute("UPDATE tasks SET task='diverged chat task' WHERE id=1")
        cs2.commit(); cs2.close()
        third = merge.merge(sources, dest)
        self.assertEqual(len(third['conflicts']), 1)
        self.assertEqual(third['conflicts'][0]['source'], 'chat')
        with sqlite3.connect(dest / 'tasks/state.sqlite3') as db:
            self.assertEqual(db.execute("SELECT count(*) FROM tasks WHERE task='diverged chat task'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT status FROM dot_source_map WHERE source='chat' AND kind='tasks' AND old_id=1").fetchone()[0], 'conflict')

    def test_rollback_restores_when_clean_and_freezes_when_increments_exist(self):
        live, ls = self.legacy_home('v7')
        ls.enqueue('existing task', 100)
        ls.db.close()
        clean = self.root / 'clean-merge'
        merge.merge([{'label': 'v7', 'home': live}], clean)
        result = merge.rollback_merge(clean, live)
        self.assertTrue(result['restored'])
        self.assertEqual(result['increments'], [])
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'frozen'):
            sqlite3.connect(clean / 'tasks/state.sqlite3').execute("INSERT INTO tasks(task,due) VALUES('x',1)")

        dirty = self.root / 'dirty-merge'
        merge.merge([{'label': 'v7', 'home': live}], dirty)
        with sqlite3.connect(dirty / 'tasks/state.sqlite3') as db:
            db.execute("INSERT INTO tasks(task,due,queue_role) VALUES('new after switch',2,'research')")
            db.commit()
        outcome = merge.rollback_merge(dirty, live)
        self.assertFalse(outcome['restored'])
        self.assertTrue(outcome['increments'])
        with sqlite3.connect(dirty / 'tasks/state.sqlite3') as db:
            # New work is preserved read-only, never replaced by an old snapshot.
            self.assertEqual(db.execute("SELECT task FROM tasks WHERE task='new after switch'").fetchone()[0], 'new after switch')
