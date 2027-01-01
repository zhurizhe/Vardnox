"""Offline T10-T12: committed state, UTC windows and receipts are the oracles."""

from datetime import datetime, timezone
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import tempfile
import threading
import unittest
from unittest.mock import patch

from vardnox.core.state import State
from vardnox.dot import operations, store
from vardnox.dot.tools import Toolbox
from vardnox.home import initialize


def utc(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp()


class DotScheduleTests(unittest.TestCase):
    def test_notify_only_preserves_due_backlog_and_future_start(self):
        for day in ('01', '05'):
            with self.subTest(day=day):
                self.new_request()
                rule = self.create(start_after=utc(f'2030-01-{day}T00:00'))
                due = utc(f'2030-01-{day}T01:00')
                now = utc('2030-01-01T01:00:01')
                with patch.object(operations.time, 'time', return_value=now):
                    result = self.call('vardnox_schedule_update', dict(id=rule['id'], version=1,
                        action='modify', changes={'notify':'always'}), 'notify')
                self.assertEqual(result['after']['next_due'], due)
                ids = operations.materialize(self.home, self.state, now)
                self.assertEqual(len(ids), 1 if day == '01' else 0)
                if ids:
                    self.assertEqual(operations.task_record(self.state.db, ids[0])['notify'], 'always')
                self.assertEqual(operations.materialize(self.home, self.state, now), [])

    def test_moved_queued_window_leaves_both_intervening_runs_available(self):
        from vardnox.dot import background
        self.config.write_text('timeout_seconds = 30\n' + self.config.read_text())
        rule = self.create(start_after=utc('2030-01-01T00:00'))
        first, = operations.materialize(self.home, self.state, utc('2030-01-01T01:00'))
        self.call('vardnox_schedule_exception', dict(id=rule['id'], version=1, action='move',
            original_due=rule['next_due'], local_time='2030-01-03T11:00'), 'move')
        seen = []
        for when in ('02T01:00', '03T01:00', '03T03:00', '04T01:00'):
            now = utc('2030-01-' + when)
            with patch.object(operations.time, 'time', return_value=now):
                def run():
                    return background.process_one(self.home, self.state, executors={'harness': lambda ctx: 'ok'})
                ident = run()
                self.assertIsNotNone(ident, when)
                seen.append(ident)
                self.assertEqual(operations.task_record(self.state.db, ident)['due'], now)
                self.assertIsNone(run())
        self.assertEqual(len(set(seen)), 4)
        self.assertEqual(seen[2], first)
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM dot_schedule_windows WHERE status='succeeded'").fetchone()[0], 4)

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        initialize(self.home)
        self.config = self.home / 'config.toml'
        self.configure()
        self.state = State(self.home)
        self.addCleanup(self.state.db.close)
        self.owner = store.owner_key(('local',) * 4, 'local')
        self.counter = 0
        self.new_request()

    def configure(self, permissions='"tasks", "schedules"', enabled=True):
        self.config.write_text('execution_enabled = ' + str(enabled).lower() + '\n[dot]\nenabled = true\npermissions = [' + permissions + ']\n')

    def new_request(self, scope='main'):
        self.counter += 1
        self.inbox = store.local_input(self.home, self.state, 'explicit instruction', scope=scope, event_id=str(self.counter))
        self.state.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (self.inbox,))
        self.box = Toolbox(self.home, self.state, self.owner, scope, inbox_id=self.inbox, branch=1)
        return self.box

    def call(self, name, args, call='call'):
        return self.box.dispatch(name, args, call)

    def create(self, **extra):
        args = dict(task='daily report', kind='cron', spec='0 9 * * *', timezone='Asia/Shanghai', notify='changes')
        args.update(extra)
        return self.call('vardnox_schedule_create', args)['after']

    def test_default_read_only_and_tool_arguments_cannot_grant_authority(self):
        self.configure('')
        box = self.new_request()
        self.assertNotIn('vardnox_schedule_create', [s['name'] for s in box.specs()])
        with self.assertRaises(ValueError):
            box.dispatch('vardnox_schedule_create', dict(task='x', owner=self.owner), 'x')
        self.configure()
        self.new_request()
        for extra in ({'owner': self.owner}, {'approved': True}, {'budget': 99}):
            with self.assertRaises(ValueError):
                self.call('vardnox_task_submit', dict(task='x', **extra))
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM tasks').fetchone()[0], 0)

    def test_dispatch_rechecks_execution_permission_request_and_branch(self):
        self.configure(enabled=False)
        with self.assertRaises(ValueError):
            self.call('vardnox_task_submit', {'task': 'x'})
        self.configure('"schedules"')
        with self.assertRaises(ValueError):
            self.call('vardnox_task_submit', {'task': 'x'})
        self.configure()
        self.state.db.execute('UPDATE dot_sessions SET branch=2')
        with self.assertRaises(ValueError):
            self.call('vardnox_task_submit', {'task': 'x'})
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM dot_operations').fetchone()[0], 0)

    def test_receipt_survives_retry_and_new_instruction_remains_independent(self):
        args = {'task': 'work offline'}
        first = self.call('vardnox_task_submit', args)
        self.assertEqual(first, self.call('vardnox_task_submit', args))
        self.assertEqual(first, self.call('vardnox_task_submit', args, 'another-call'))
        with self.assertRaises(ValueError):
            self.call('vardnox_task_submit', {'task': 'changed'}, 'call')
        with self.assertRaises(ValueError):
            self.call('vardnox_task_submit', {'task': 'changed'}, 'another-call')
        self.assertEqual(len(self.call('vardnox_receipts', {})['receipts']), 1)
        self.new_request()
        second = self.call('vardnox_task_submit', args)
        self.assertNotEqual(first['after']['id'], second['after']['id'])
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM tasks').fetchone()[0], 2)

    def test_task_supplement_queued_cancel_and_running_cancel_request(self):
        task = self.call('vardnox_task_submit', {'task': 'investigate'})['after']
        updated = self.call('vardnox_task_update', {'id': task['id'], 'version': 1, 'action': 'supplement', 'text': 'use only local files'}, 'supplement')['after']
        self.assertEqual(updated['version'], 2)
        cancelled = self.call('vardnox_task_update', {'id': task['id'], 'version': 2, 'action': 'cancel'}, 'cancel')['after']
        self.assertEqual(cancelled['status'], 'cancelled')
        another = self.call('vardnox_task_submit', {'task': 'active'}, 'active')['after']
        self.state.db.execute("UPDATE tasks SET status='running' WHERE id=?", (another['id'],))
        result = self.call('vardnox_task_update', {'id': another['id'], 'version': 1, 'action': 'cancel'}, 'cancel-active')['after']
        self.assertEqual(result['status'], 'running')
        self.assertTrue(result['cancel_requested'])

    def test_explicit_id_version_keeps_other_schedule_and_returns_before_after(self):
        first = self.create()
        self.new_request()
        other = self.create()
        before_count = self.state.db.execute('SELECT count(*) FROM schedules').fetchone()[0]
        changed = self.call('vardnox_schedule_update', {'id': first['id'], 'version': 1, 'action': 'modify', 'changes': {'spec': '0 10 * * *'}}, 'update')
        self.assertEqual(changed['before']['spec'], '0 9 * * *')
        self.assertEqual(changed['after']['spec'], '0 10 * * *')
        self.assertEqual(changed['after']['id'], first['id'])
        self.assertEqual(changed['after']['version'], 2)
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM schedules').fetchone()[0], before_count)
        self.assertEqual(self.state.db.execute('SELECT spec FROM schedules WHERE id=?', (other['id'],)).fetchone()[0], '0 9 * * *')
        with self.assertRaisesRegex(ValueError, 'version_conflict'):
            self.call('vardnox_schedule_update', {'id': first['id'], 'version': 1, 'action': 'pause'}, 'stale')

    def test_once_and_three_utc_windows_with_single_exception(self):
        rule = self.create(kind='once', spec='2030-01-02T09:00:00')
        self.assertEqual(rule['next_due'], utc('2030-01-02T01:00:00'))
        ids = operations.materialize(self.home, self.state, utc('2030-01-02T01:00:00'))
        self.assertEqual(len(ids), 1)
        self.assertEqual(operations.materialize(self.home, self.state, utc('2030-01-03T01:00:00')), [])
        self.new_request()
        rule = self.create(start_after=utc('2030-01-01T00:00:00'))
        original = utc('2030-01-02T01:00:00')
        self.call('vardnox_schedule_exception', {'id': rule['id'], 'version': 1, 'original_due': original, 'action': 'move', 'local_time': '2030-01-02T10:00:00'}, 'move')
        for stamp, expected in [('2030-01-01T01:00:00', 1), ('2030-01-02T01:00:00', 0), ('2030-01-02T02:00:00', 1), ('2030-01-03T01:00:00', 1)]:
            new = operations.materialize(self.home, self.state, utc(stamp))
            self.assertEqual(len(new), expected, stamp)
            for ident in new:
                self.state.db.execute("UPDATE tasks SET status='completed' WHERE id=?", (ident,))
        windows = self.state.db.execute('SELECT original_due,due FROM dot_schedule_windows WHERE schedule_id=? ORDER BY original_due', (rule['id'],)).fetchall()
        self.assertEqual([r['original_due'] for r in windows], [utc('2030-01-01T01:00:00'), original, utc('2030-01-03T01:00:00')])
        self.assertEqual(windows[1]['due'], utc('2030-01-02T02:00:00'))

    def test_dst_nonexistent_and_ambiguous_require_explicit_disambiguation(self):
        for local in ('2030-03-10T02:30:00', '2030-11-03T01:30:00'):
            with self.assertRaisesRegex(ValueError, 'local_time'):
                self.create(kind='once', spec=local, timezone='America/New_York')
        rule = self.create(kind='once', spec='2030-11-03T01:30:00', timezone='America/New_York', fold=1)
        self.assertEqual(rule['next_due'], utc('2030-11-03T06:30:00'))

    def test_pause_resume_cancel_and_notification_noop(self):
        rule = self.create(start_after=utc('2030-01-01T00:00:00'))
        paused = self.call('vardnox_schedule_update', {'id': rule['id'], 'version': 1, 'action': 'pause'}, 'pause')['after']
        count = self.state.db.execute('SELECT count(*) FROM deliveries').fetchone()[0]
        result = self.call('vardnox_schedule_update', {'id': rule['id'], 'version': paused['version'], 'action': 'pause'}, 'pause-again')
        self.assertFalse(result['changed'])
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM deliveries').fetchone()[0], count)
        self.assertEqual(operations.materialize(self.home, self.state, utc('2030-01-05T01:00:00')), [])
        resumed = self.call('vardnox_schedule_update', {'id': rule['id'], 'version': paused['version'], 'action': 'resume'}, 'resume')['after']
        self.assertGreater(resumed['next_due'], result['observed_at'])
        self.call('vardnox_schedule_update', {'id': rule['id'], 'version': resumed['version'], 'action': 'cancel'}, 'cancel')
        self.assertEqual(operations.materialize(self.home, self.state, utc('2030-01-06T01:00:00')), [])

    def test_queued_change_and_claimed_exception_are_serialized(self):
        rule = self.create(start_after=utc('2030-01-01T00:00:00'))
        ids = operations.materialize(self.home, self.state, utc('2030-01-01T01:00:00'))
        original = utc('2030-01-01T01:00:00')
        result = self.call('vardnox_schedule_exception', {'id': rule['id'], 'version': 1, 'original_due': original, 'action': 'move', 'local_time': '2030-01-01T10:00:00'}, 'move')
        self.assertEqual(result['queued'][0]['id'], ids[0])
        self.assertEqual(self.state.db.execute('SELECT due FROM tasks WHERE id=?', (ids[0],)).fetchone()[0], utc('2030-01-01T02:00:00'))
        self.state.db.execute("UPDATE tasks SET status='running' WHERE id=?", (ids[0],))
        with self.assertRaisesRegex(ValueError, 'already_claimed'):
            self.call('vardnox_schedule_exception', {'id': rule['id'], 'version': result['after']['version'], 'original_due': original, 'action': 'skip'}, 'skip')
        self.assertEqual(len(operations.materialize(self.home, self.state, utc('2030-01-01T03:00:00'))), 0)

    def test_permanent_change_cancels_only_queued_and_reports_claimed(self):
        rule = self.create(start_after=utc('2030-01-01T00:00:00'))
        ids = operations.materialize(self.home, self.state, utc('2030-01-01T01:00:00'))
        changed = self.call('vardnox_schedule_update', {'id': rule['id'], 'version': 1, 'action': 'modify', 'changes': {'spec': '0 10 * * *'}}, 'modify')
        self.assertEqual(changed['queued'][0]['status'], 'cancelled')
        self.assertEqual(self.state.db.execute('SELECT status FROM tasks WHERE id=?', (ids[0],)).fetchone()[0], 'cancelled')
        self.assertEqual(changed['claimed'], [])

    def test_window_uniqueness_and_coalesced_catchup(self):
        rule = self.create(start_after=utc('2030-01-01T00:00:00'))
        now = utc('2030-01-05T02:00:00')
        ids = operations.materialize(self.home, self.state, now)
        self.assertEqual(len(ids), 1)
        self.assertEqual(operations.materialize(self.home, self.state, now), [])
        self.assertEqual(self.state.db.execute('SELECT next_due FROM schedules WHERE id=?', (rule['id'],)).fetchone()[0], utc('2030-01-06T01:00:00'))
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM dot_schedule_windows WHERE schedule_id=?', (rule['id'],)).fetchone()[0], 5)

    def test_materializer_observes_disabled_execution_and_revoked_permission(self):
        self.create(start_after=utc('2030-01-01T00:00:00'))
        self.configure(enabled=False)
        self.assertEqual(operations.materialize(self.home, self.state, utc('2030-01-01T01:00:00')), [])
        self.configure('"tasks"')
        self.assertEqual(operations.materialize(self.home, self.state, utc('2030-01-01T01:00:00')), [])
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM tasks').fetchone()[0], 0)

    def test_large_catchup_is_one_task_even_after_worker_finishes_batch(self):
        rule = self.create(start_after=utc('2030-01-01T00:00:00'))
        now = utc('2030-01-05T02:00:00')
        with patch.object(operations, 'WINDOW_BATCH', 2):
            ids = operations.materialize(self.home, self.state, now)
        self.assertEqual(len(ids), 1)
        self.state.db.execute("UPDATE tasks SET status='completed' WHERE id=?", (ids[0],))
        self.assertEqual(operations.materialize(self.home, self.state, now), [])
        self.assertEqual(self.state.db.execute('SELECT coalesced_through FROM dot_schedule_meta WHERE schedule_id=?', (rule['id'],)).fetchone()[0], now)

    def test_thread_scope_and_legacy_history_are_readonly(self):
        rule = self.create()
        other = self.new_request(scope='thread:elsewhere')
        self.assertEqual(other.schedules()['schedules'], [])
        with self.assertRaises(ValueError):
            other.dispatch('vardnox_schedule_update', {'id': rule['id'], 'version': 1, 'action': 'cancel'}, 'x')
        legacy = self.state.add_schedule('legacy', 'cron', '0 9 * * *', utc('2030-01-01T01:00:00'))
        self.state.db.execute("INSERT INTO dot_owners VALUES('schedule',?,?,?)", (legacy, self.owner, 'thread:elsewhere'))
        records = other.schedules()['schedules']
        self.assertEqual(records[0]['source'], 'schedules')
        self.assertTrue(records[0]['read_only'])
        with self.assertRaises(ValueError):
            other.dispatch('vardnox_schedule_update', {'id': legacy, 'version': 1, 'action': 'cancel'}, 'y')

    def test_main_dm_schedule_reads_share_identity_but_not_threads_or_writes(self):
        self.config.write_text(self.config.read_text() + '\n[slack]\nenabled=true\napp_id="A1"\nteam_id="T1"\nuser_id="U1"\n')
        first_owner = store.owner_key(('A1', 'T1', 'U1', 'B1'), 'D1')
        other_owner = store.owner_key(('A1', 'T1', 'U1', 'B1'), 'D2')
        ident = store.ingest(self.home, self.state, first_owner, 'main', 'dm', 'authorized')
        self.state.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (ident,))
        self.box = Toolbox(self.home, self.state, first_owner, 'main', inbox_id=ident, branch=1)
        rule = self.create()
        other = Toolbox(self.home, self.state, other_owner, 'main')
        self.assertEqual(other.schedules()['schedules'][0]['id'], rule['id'])
        thread = Toolbox(self.home, self.state, other_owner, 'thread:100')
        self.assertEqual(thread.schedules()['schedules'], [])
        other_user = Toolbox(self.home, self.state, store.owner_key(('A1', 'T1', 'U2', 'B1'), 'D2'), 'main')
        self.assertEqual(other_user.schedules()['schedules'], [])

    def test_early_exception_and_skip_leave_later_regular_windows_unchanged(self):
        rule = self.create(start_after=utc('2030-01-01T00:00:00'))
        second = utc('2030-01-02T01:00:00')
        result = self.call('vardnox_schedule_exception', {'id': rule['id'], 'version': 1, 'original_due': second, 'action': 'move', 'local_time': '2030-01-01T10:00:00'}, 'early')
        first = operations.materialize(self.home, self.state, utc('2030-01-01T01:00:00'))
        self.state.db.execute("UPDATE tasks SET status='completed' WHERE id=?", (first[0],))
        early = operations.materialize(self.home, self.state, utc('2030-01-01T02:00:00'))
        self.assertEqual(len(early), 1)
        self.state.db.execute("UPDATE tasks SET status='completed' WHERE id=?", (early[0],))
        self.assertEqual(operations.materialize(self.home, self.state, second), [])
        self.call('vardnox_schedule_exception', {'id': rule['id'], 'version': result['after']['version'], 'original_due': utc('2030-01-03T01:00:00'), 'action': 'skip'}, 'skip')
        self.assertEqual(operations.materialize(self.home, self.state, utc('2030-01-03T01:00:00')), [])
        self.assertEqual(len(operations.materialize(self.home, self.state, utc('2030-01-04T01:00:00'))), 1)

    def test_background_receipt_keeps_original_reply_position_and_schedule_has_no_duplicate_notice(self):
        before = self.state.db.execute('SELECT count(*) FROM deliveries').fetchone()[0]
        self.create()
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM deliveries').fetchone()[0], before)
        result = self.call('vardnox_task_submit', {'task': 'background'}, 'submit')
        row = self.state.db.execute('SELECT d.*,o.owner,o.scope FROM deliveries d JOIN dot_delivery_owners o ON o.delivery_id=d.id WHERE d.id=?', (result['delivery_id'],)).fetchone()
        self.assertEqual(row['owner'], self.owner)
        self.assertEqual(row['channel'], 'local')
        self.assertEqual(row['scope'], 'main')
        self.assertEqual(row['thread_ts'], '')

    def test_two_connections_refuse_stale_version_and_repeat_materialization(self):
        rule = self.create(start_after=utc('2030-01-01T00:00:00'))
        second = State(self.home)
        self.addCleanup(second.db.close)
        other = Toolbox(self.home, second, self.owner, 'main', inbox_id=self.inbox, branch=1)
        self.call('vardnox_schedule_update', {'id': rule['id'], 'version': 1, 'action': 'modify', 'changes': {'task': 'new'}}, 'one')
        with self.assertRaisesRegex(ValueError, 'version_conflict'):
            other.dispatch('vardnox_schedule_update', {'id': rule['id'], 'version': 1, 'action': 'pause'}, 'two')
        now = utc('2030-01-01T01:00:00')
        self.assertEqual(len(operations.materialize(self.home, self.state, now)), 1)
        self.assertEqual(operations.materialize(self.home, second, now), [])

    def test_concurrent_changes_commit_one_version_without_silent_overwrite(self):
        rule = self.create()
        ready = threading.Barrier(2)
        def change(action):
            state = State(self.home)
            try:
                box = Toolbox(self.home, state, self.owner, 'main', inbox_id=self.inbox, branch=1)
                ready.wait(timeout=3)
                try:
                    return box.dispatch('vardnox_schedule_update', {'id': rule['id'], 'version': 1, 'action': action}, action)['after']['version']
                except ValueError as exc:
                    return str(exc)
            finally:
                state.db.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(change, ('pause', 'cancel')))
        self.assertEqual(sorted(str(v) for v in result), ['2', 'version_conflict'])

    def test_resume_does_not_replay_exception_that_elapsed_while_paused(self):
        rule = self.create(start_after=utc('2030-01-01T00:00:00'))
        moved = self.call('vardnox_schedule_exception', {'id': rule['id'], 'version': 1,
            'original_due': utc('2030-01-06T01:00:00'), 'action': 'move', 'local_time': '2030-01-03T10:00:00'}, 'move')
        paused = self.call('vardnox_schedule_update', {'id': rule['id'], 'version': moved['after']['version'], 'action': 'pause'}, 'pause')
        now = utc('2030-01-04T03:00:00')
        with patch.object(operations.time, 'time', return_value=now):
            self.call('vardnox_schedule_update', {'id': rule['id'], 'version': paused['after']['version'], 'action': 'resume'}, 'resume')
        self.assertEqual(operations.materialize(self.home, self.state, now), [])
        ids = operations.materialize(self.home, self.state, utc('2030-01-05T01:00:00'))
        self.assertEqual(len(ids), 1)
        self.state.db.execute("UPDATE tasks SET status='completed' WHERE id=?", (ids[0],))
        self.assertEqual(operations.materialize(self.home, self.state, utc('2030-01-06T01:00:00')), [])

    def test_notify_change_preserves_queued_work(self):
        rule = self.create(start_after=utc('2030-01-01T00:00:00'))
        task = operations.materialize(self.home, self.state, utc('2030-01-01T01:00:00'))[0]
        self.call('vardnox_schedule_update', {'id': rule['id'], 'version': 1, 'action': 'modify', 'changes': {'notify': 'none'}}, 'notify')
        self.assertEqual(self.state.db.execute('SELECT status FROM tasks WHERE id=?', (task,)).fetchone()[0], 'queued')
        self.assertEqual(self.state.db.execute('SELECT notify FROM dot_task_meta WHERE task_id=?', (task,)).fetchone()[0], 'none')


if __name__ == '__main__':
    unittest.main()
