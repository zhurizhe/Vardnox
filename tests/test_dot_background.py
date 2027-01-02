"""T13-T15: task effects, independent foreground, stop evidence and delivery order."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from test_dot_session import DOT
from vardnox import slack
from vardnox.core import outbox, service_state
from vardnox.core.governance import read_config
from vardnox.core.policy import Policy, load_policy, utc_day
from vardnox.core.state import State
from vardnox.dot import background, budget, operations, session, store, worker
from vardnox.dot.tools import Toolbox
from vardnox.editions.app_server import NativeError, Reply
from vardnox.home import initialize


class BackgroundTests(unittest.TestCase):
    def test_deferred_claim_restart_preserves_regular_queue_and_cancellation(self):
        now = 1893456000
        with patch.object(time, 'time', return_value=now):
            rule = self.operation('vardnox_schedule_create', dict(task='periodic', spec='* * * * *',
                kind='cron', timezone='UTC', start_after=now-60))
            first, = operations.materialize(self.home, self.state, now)
            self.operation('vardnox_schedule_exception', dict(id=rule['id'], version=1,
                original_due=now, action='move', local_time='2030-01-01T00:01:00'))
        with patch.object(time, 'time', return_value=now+60):
            regular, = operations.materialize(self.home, self.state, now+60)
            claimed, _ = background._claim(self.home, self.state, read_config(self.home))
            self.assertEqual(claimed['id'], first)
            background.recover(self.home, self.state)
            self.assertEqual(self.job(regular)['status'], 'queued')
            self.update(first, 'cancel')
            self.update(first, 'cancel')
            self.assertEqual(self.job(first)['status'], 'cancelled')
            self.assertEqual(self.process(), regular)
            self.assertIsNone(self.process())

    def test_cancelled_claim_recovery_releases_next_schedule_window(self):
        now = 1893456000
        with patch.object(time, 'time', return_value=now):
            self.operation('vardnox_schedule_create', dict(task='periodic', spec='* * * * *',
                kind='cron', timezone='UTC', start_after=now-60))
            ident, = operations.materialize(self.home, self.state, now)
            background._claim(self.home, self.state, read_config(self.home))
            self.update(ident, 'cancel')
            background.recover(self.home, self.state)
            background.recover(self.home, self.state)
            self.assertEqual(self.job(ident)['status'], 'cancelled')
            self.assertEqual(sum('cancelled' in d['payload'] for d in self.deliveries(ident)), 1)
            self.assertIsNone(self.process())
            self.assertEqual(self.calls, [])
            self.assertEqual(self.state.db.execute('SELECT status FROM dot_schedule_windows').fetchone()[0], 'cancelled')
        with patch.object(time, 'time', return_value=now+60):
            next_id = self.process()
            self.assertIsNotNone(next_id)
            self.assertNotEqual(ident, next_id)
            self.assertEqual(self.job(next_id)['status'], 'succeeded')
            self.assertIsNone(self.process())

    def test_authorised_resume_after_failure_restores_actual_future_work(self):
        self.config.write_text(self.text.replace('[policy]', '[policy]\nfailure_threshold = 1'))
        now = 1893456000
        with patch.object(time, 'time', return_value=now):
            rule = self.operation('vardnox_schedule_create', dict(task='periodic', spec='* * * * *',
                kind='cron', timezone='UTC', start_after=now-60))
            with patch.object(background.native, 'open_server', side_effect=NativeError('quota')):
                failed = background.process_one(self.home, self.state)
            self.assertEqual(self.job(failed)['status'], 'failed')
        with patch.object(time, 'time', return_value=now+121):
            with self.state.write_transaction():
                self.state.policy.resume(time.time())
            self.assertIsNone(self.process())
            paused = operations.schedule_record(self.state.db, rule['id'])
            self.assertEqual(paused['status'], 'paused')
            self.assertGreater(paused['version'], rule['version'])
            with self.assertRaisesRegex(ValueError, 'version_conflict'):
                self.operation('vardnox_schedule_update', dict(id=rule['id'], version=rule['version'], action='resume'))
            active = self.operation('vardnox_schedule_update', dict(id=rule['id'], version=paused['version'], action='resume'))
            self.assertEqual((active['status'], active['enabled'], active['next_due']), ('active', 1, now+180))
            self.assertEqual((active['auto_pause_reason'], active['failure_count']), (None, 0))
            self.assertIsNone(self.process())
        with patch.object(time, 'time', return_value=now+180):
            self.assertEqual(self.job(self.process())['status'], 'succeeded')
            self.assertIsNone(self.process())

    def test_legacy_auto_pause_requires_explicit_resume_and_keeps_global_gate(self):
        rule = self.operation('vardnox_schedule_create', dict(task='old v8', spec='* * * * *',
            kind='cron', timezone='UTC'))
        self.state.db.execute("""UPDATE schedules SET enabled=0,auto_pause_reason='consecutive_failures',
            failure_count=3 WHERE id=?""", (rule['id'],))
        self.state.db.execute("UPDATE policy_state SET pause_reason='consecutive_failures'")
        edited = self.operation('vardnox_schedule_update', dict(id=rule['id'], version=1,
            action='modify', changes={'notify':'none'}))
        self.assertEqual((edited['status'], edited['enabled']), ('paused', 0))
        self.assertIsNotNone(edited['auto_pause_reason'])
        active = self.operation('vardnox_schedule_update', dict(id=rule['id'], version=2, action='resume'))
        self.assertIsNone(active['auto_pause_reason'])
        self.assertIn('consecutive_failures', self.state.policy.reasons(time.time()))
        self.assertEqual(operations.materialize(self.home, self.state, active['next_due']), [])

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
        self.calls = []
        self.hook = None
        self.answer = 'result-from-observed-data'
        self.close_error = False

    def request(self):
        self.counter += 1
        ident = store.ingest(self.home, self.state, self.owner, 'thread:101.1', str(self.counter), 'explicit delegation', thread_ts='101.1')
        self.state.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (ident,))
        return ident, Toolbox(self.home, self.state, self.owner, 'thread:101.1', inbox_id=ident, branch=1)

    def operation(self, name, args):
        ident, box = self.request()
        try:
            return box.dispatch(name, args, 'tool-call')['after']
        finally:
            self.state.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (ident,))

    def submit(self, text='inspect a supplied goal', **args):
        return self.operation('vardnox_task_submit', dict(task=text, **args))['id']

    def update(self, ident, action, **args):
        return self.operation('vardnox_task_update', dict(id=ident, version=self.job(ident)['version'], action=action, **args))

    def job(self, ident):
        return operations.task_record(self.state.db, ident)

    def fake_server(self, home, config, role, owner):
        test = self
        class Server:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.close()
            def close(self):
                if test.close_error:
                    raise NativeError('needs_review')
            def turn(self, text, thread, specs, instructions, dispatch, timeout, **callbacks):
                test.calls.append((role, owner, text, thread, specs))
                callbacks['on_start'](role + '-thread', 'turn')
                if test.hook:
                    test.hook(role, dispatch, callbacks)
                return Reply(role + '-thread', 'turn', test.answer)
        return Server()

    def process(self, **args):
        with patch.object(background.native, 'open_server', side_effect=self.fake_server):
            return background.process_one(self.home, self.state, **args)

    def deliveries(self, ident):
        return [dict(r) for r in self.state.db.execute('SELECT * FROM deliveries WHERE task_id=? ORDER BY id', (ident,))]

    def test_independent_native_task_has_bound_tools_and_ordered_original_thread(self):
        ident = self.submit()
        def hook(role, dispatch, callbacks):
            self.assertFalse(self.state.db.in_transaction)
            self.assertEqual(dispatch('vardnox_status', {}, 's')['task']['id'], ident)
            dispatch('vardnox_progress', {'text': '已核对输入。'}, 'p')
            for name in ('vardnox_task_submit', 'vardnox_schedule_create', 'vardnox_receipts'):
                with self.assertRaises(ValueError):
                    dispatch(name, {}, 'denied')
        self.hook = hook
        self.assertEqual(self.process(), ident)
        self.assertEqual(self.job(ident)['status'], 'succeeded')
        self.assertIsNone(self.process())
        self.assertEqual(len(self.calls), 1)
        role, owner, text, thread, specs = self.calls[0]
        self.assertEqual(role, 'research')
        self.assertIsNone(thread)
        self.assertIn(str(ident), owner)
        self.assertEqual({s['name'] for s in specs}, {'vardnox_status', 'vardnox_progress'})
        messages = self.deliveries(ident)
        self.assertEqual(len(messages), 4)
        self.assertIn('queued', messages[0]['payload'])
        self.assertIn('running', messages[1]['payload'])
        self.assertIn('已核对输入', messages[2]['payload'])
        self.assertIn(self.answer, messages[3]['payload'])
        self.assertTrue(all(r['thread_ts'] == '101.1' and r['channel'] == 'D1' for r in messages))
        self.assertEqual(self.state.policy.used(utc_day(time.time())), 1)

    def test_default_worker_front_replies_while_background_is_blocked(self):
        ident = self.submit()
        foreground = store.ingest(self.home, self.state, self.owner, 'main', 'chat', 'continue chatting')
        started = threading.Event()
        observed = []
        def hook(role, dispatch, callbacks):
            if role == 'chat':
                self.assertTrue(started.wait(2))
                return
            started.set()
            # Check the committed visible reply, not just entry to a fake turn.
            probe = State(self.home)
            try:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    row = probe.db.execute('SELECT status,delivery_id FROM dot_inbox WHERE id=?', (foreground,)).fetchone()
                    if row['status'] == 'completed' and row['delivery_id']:
                        observed.append(row['status'])
                        break
                    time.sleep(.01)
                self.assertEqual(observed, ['completed'])
                self.assertEqual(service_state.worker_snapshot(probe.db, role='research')['current_task'], ident)
                # The other role must not recover or own this running task.
                self.assertEqual(probe.db.execute('SELECT status FROM tasks WHERE id=?', (ident,)).fetchone()[0], 'running')
            finally:
                probe.db.close()
        self.hook = hook
        with patch.object(background.native, 'open_server', side_effect=self.fake_server):
            worker.work(self.home, self.state, once=True)
        self.assertEqual(observed, ['completed'])
        self.assertEqual(self.job(ident)['status'], 'succeeded')
        self.assertEqual({r[0] for r in self.calls}, {'chat', 'research'})
        self.assertEqual(self.state.policy.used(utc_day(time.time())) + Policy(self.state.db, 'chat').used(utc_day(time.time())), 2)

    def test_supplement_targets_job_and_cancel_waits_for_verified_close(self):
        first, other = self.submit(), self.submit('other task')
        def hook(role, dispatch, callbacks):
            self.update(other, 'supplement', text='not for current job')
            self.assertIsNone(callbacks['control']())
            self.update(first, 'supplement', text='new constraint')
            self.assertEqual(callbacks['control'](), ('steer', '\nnew constraint'))
            self.assertIsNone(callbacks['control']())
            reply = self.update(first, 'cancel')
            self.assertEqual(reply['status'], 'running')
            self.assertEqual(callbacks['control'](), 'interrupt')
            self.assertEqual(self.job(first)['status'], 'running')
            raise NativeError('interrupted')
        self.hook = hook
        self.process()
        self.assertEqual(self.job(first)['status'], 'cancelled')
        self.assertEqual(self.job(other)['status'], 'queued')
        self.assertIn('已确认本次进程停止', self.deliveries(first)[-1]['payload'])

    def test_unconfirmed_close_never_claims_stopped_or_starts_another_job(self):
        first, other = self.submit(), self.submit('later')
        self.close_error = True
        self.hook = lambda role, dispatch, callbacks: self.update(first, 'cancel')
        self.process()
        self.assertEqual(self.job(first)['status'], 'needs_review')
        self.assertNotIn('已确认', self.deliveries(first)[-1]['payload'])
        self.assertIsNone(self.process())
        self.assertEqual(self.job(other)['status'], 'queued')

    def test_completion_wins_late_cancellation_without_losing_result(self):
        ident = self.submit()
        self.hook = lambda role, dispatch, callbacks: self.update(ident, 'cancel')
        self.process()
        self.assertEqual(self.job(ident)['status'], 'succeeded')
        self.assertTrue(self.job(ident)['cancel_requested'])
        self.assertEqual(self.job(ident)['result'], self.answer)

    def test_queued_cancellation_and_legacy_history_never_execute(self):
        cancelled = self.submit()
        self.update(cancelled, 'cancel')
        legacy = self.state.enqueue('old authorised-looking text', 0)
        self.state.db.execute("INSERT INTO schedules(task,kind,spec,next_due,created) VALUES('old','interval','1',0,0)")
        with patch('vardnox.core.state.State.materialize', side_effect=AssertionError('legacy scheduling')):
            self.assertIsNone(self.process())
        self.assertEqual(self.calls, [])
        self.assertEqual(self.job(cancelled)['status'], 'cancelled')
        self.assertEqual(self.state.db.execute('SELECT status FROM tasks WHERE id=?', (legacy,)).fetchone()[0], 'queued')

    def test_recovery_only_requeues_uninvoked_claim_and_preserves_other_role(self):
        first = self.submit()
        self.state.db.execute("UPDATE tasks SET status='running' WHERE id=?", (first,))
        self.state.db.execute('INSERT INTO dot_job_runs(task_id) VALUES(?)', (first,))
        foreground = store.ingest(self.home, self.state, self.owner, 'main', 'active-chat', 'active')
        self.state.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (foreground,))
        background.recover(self.home, self.state)
        self.assertEqual(self.job(first)['status'], 'queued')
        self.assertEqual(self.state.db.execute('SELECT status FROM dot_inbox WHERE id=?', (foreground,)).fetchone()[0], 'running')
        self.state.db.execute("UPDATE tasks SET status='running' WHERE id=?", (first,))
        self.state.db.execute("INSERT INTO dot_job_runs(task_id,stage) VALUES(?,'starting')", (first,))
        background.recover(self.home, self.state)
        count = len(self.deliveries(first))
        background.recover(self.home, self.state)
        self.assertEqual(self.job(first)['status'], 'needs_review')
        self.assertEqual(len(self.deliveries(first)), count)
        self.assertIsNone(self.process())
        self.assertEqual(self.calls, [])

    def test_crash_after_committed_tool_effect_never_replays(self):
        ident = self.submit()
        effects = []
        def hook(role, dispatch, callbacks):
            dispatch('vardnox_progress', {'text': '已记录一次观察'}, 'committed')
            effects.append('effect')
            raise KeyboardInterrupt()
        self.hook = hook
        with self.assertRaises(KeyboardInterrupt):
            self.process()
        self.assertEqual(self.job(ident)['status'], 'running')
        background.recover(self.home, self.state)
        self.assertIsNone(self.process())
        self.assertEqual(effects, ['effect'])
        self.assertEqual(self.job(ident)['status'], 'needs_review')
        self.assertEqual(self.state.db.execute('SELECT outcome FROM call_attempts').fetchone()[0], 'needs_review')

    def test_committed_result_and_uncertain_delivery_are_not_reexecuted(self):
        ident = self.submit()
        self.process()
        terminal = self.deliveries(ident)[-1]['id']
        outbox.mark_unconfirmed(self.state.db, terminal, 'missing_receipt', time.time())
        background.recover(self.home, self.state)
        self.assertIsNone(self.process())
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.deliveries(ident)[-1]['state'], 'unconfirmed')

    def test_shared_historical_budget_and_script_executor_uses_no_model(self):
        self.config.write_text(self.text.replace('daily_call_limit = 20', 'daily_call_limit = 1'))
        Policy(self.state.db, 'chat').charge_day(utc_day(time.time()))
        native_job = self.submit()
        script_job = self.submit('deterministic supplied script')
        self.state.db.execute("UPDATE dot_task_meta SET execution_mode='script',script_version='v1' WHERE task_id=?", (script_job,))
        self.assertEqual(self.process(executors={'script': lambda ctx: 'computed 37'}), script_job)
        self.assertEqual(self.job(native_job)['status'], 'queued')
        self.assertEqual(self.calls, [])
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM call_attempts').fetchone()[0], 0)
        self.assertEqual(self.job(script_job)['result'], 'computed 37')

    def test_due_script_schedule_materializes_after_model_budget_exhaustion(self):
        self.config.write_text(self.text.replace('daily_call_limit = 20', 'daily_call_limit = 1'))
        rule = self.operation('vardnox_schedule_create', dict(task='mechanical report', kind='cron', spec='* * * * *', timezone='UTC'))
        self.state.db.execute("UPDATE dot_schedule_meta SET execution_mode='script',script_version='verified-v1' WHERE schedule_id=?", (rule['id'],))
        self.state.db.execute('UPDATE schedules SET next_due=? WHERE id=?', (time.time() - 1, rule['id']))
        with self.state.write_transaction():
            self.state.policy.configure(load_policy(read_config(self.home)), time.time())
            self.state.policy.charge_day(utc_day(time.time()))
        ident = self.process(executors={'script': lambda ctx: 'scheduled calculation'})
        self.assertIsNotNone(ident)
        self.assertEqual(self.job(ident)['status'], 'succeeded')
        self.assertEqual(self.calls, [])
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM call_attempts').fetchone()[0], 0)

    def test_foreground_wins_last_attempt_after_background_claim(self):
        self.config.write_text(self.text.replace('daily_call_limit = 20', 'daily_call_limit = 1'))
        ident = self.submit()
        original = background._claim
        def claim(*args):
            result = original(*args)
            with self.state.write_transaction():
                Policy(self.state.db).charge_day(utc_day(time.time()))
            return result
        with patch.object(background, '_claim', side_effect=claim):
            self.assertIsNone(self.process())
        self.assertEqual(self.job(ident)['status'], 'queued')
        self.assertEqual(self.calls, [])
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM call_attempts').fetchone()[0], 0)

    def test_failure_gate_blocks_both_roles_without_repeating_failed_task(self):
        # T38: research local failure stops further research work but keeps the
        # foreground chat available (only the shared daily cap is shared).
        self.config.write_text(self.text.replace('[policy]', '[policy]\nfailure_threshold = 1'))
        first, other = self.submit(), self.submit('later')
        with patch.object(background.native, 'open_server', side_effect=NativeError('quota')):
            background.process_one(self.home, self.state)
        self.assertEqual(self.job(first)['status'], 'failed')
        self.assertIsNone(self.process())
        self.assertEqual(self.job(other)['status'], 'queued')
        self.assertIn('consecutive_failures', self.state.policy.reasons(time.time()))
        self.assertNotIn('consecutive_failures', Policy(self.state.db, 'chat').reasons(time.time()))
        ident = store.ingest(self.home, self.state, self.owner, 'main', 'next', 'continue')
        with self.state.write_transaction():
            self.assertGreater(budget.reserve(self.state, read_config(self.home), inbox_id=ident), 0)
        self.assertIsNone(self.process())

    def test_revoke_or_disable_while_running_interrupts_and_never_returns_private_result(self):
        ident = self.submit()
        def hook(role, dispatch, callbacks):
            self.config.write_text(self.text.replace('user_id = "U1"', 'user_id = "U2"'))
            self.assertEqual(callbacks['control'](), 'interrupt')
            raise NativeError('interrupted')
        self.hook = hook
        self.process()
        self.assertEqual(self.job(ident)['error_code'], 'permission_changed')
        self.assertEqual(self.job(ident)['status'], 'failed')
        self.assertNotIn(self.answer, str(self.deliveries(ident)))
        self.assertEqual(len(self.deliveries(ident)), 2)

    def test_execution_switch_and_permission_revocation_prevent_claim(self):
        ident = self.submit()
        for config in (self.text.replace('execution_enabled = true', 'execution_enabled = false'),
                       self.text.replace('permissions = ["tasks", "schedules"]', 'permissions = []')):
            self.config.write_text(config)
            self.assertIsNone(self.process())
            self.assertEqual(self.job(ident)['status'], 'queued')
        self.assertEqual(self.calls, [])

    def test_changes_baseline_and_none_do_not_emit_repeated_progress(self):
        silent = self.submit(notify='none')
        self.process()
        self.assertEqual(self.deliveries(silent), [])
        rule = self.operation('vardnox_schedule_create', dict(task='measure same value', kind='cron', spec='* * * * *', timezone='UTC', notify='changes'))
        ids = []
        for answer in ('value = 8', 'value = 8', 'value = 9'):
            self.answer = answer
            self.state.db.execute('UPDATE schedules SET next_due=? WHERE id=?', (time.time() - 1, rule['id']))
            ids.append(self.process())
        self.assertEqual([len(self.deliveries(i)) for i in ids], [1, 0, 1])
        self.assertEqual(self.state.db.execute('SELECT result_digest FROM dot_schedule_meta').fetchone()[0], outbox.result_digest('value = 9'))

    def test_uncertain_receipt_holds_only_its_task_terminal(self):
        ident = self.submit()
        self.process()
        bridge = slack.Bridge(self.home, slack.load_slack_config(read_config(self.home)), 'B1')
        web = Mock()
        web.chat_postMessage.return_value = {'ok': True, 'channel': 'wrong', 'ts': '2.1'}
        bridge.deliver_one(self.state, web)
        self.assertEqual(self.deliveries(ident)[0]['state'], 'unconfirmed')
        bridge.deliver_one(self.state, web)
        self.assertEqual(web.chat_postMessage.call_count, 1)
        store.ingest(self.home, self.state, self.owner, 'main', 'status', '状态')
        web.chat_postMessage.return_value = {'ok': True, 'channel': 'D1', 'ts': '3.1'}
        bridge.deliver_one(self.state, web)
        self.assertEqual(web.chat_postMessage.call_count, 2)
        self.assertIn('local_attempts', web.chat_postMessage.call_args.kwargs['text'])

    def test_research_lock_blocks_second_owner_without_recovering_active_job(self):
        ident = self.submit()
        with worker.owned(self.home, self.state, 'research'):
            self.state.db.execute("UPDATE tasks SET status='running' WHERE id=?", (ident,))
            with self.assertRaises(BlockingIOError):
                worker.work(self.home, self.state, once=True, role='research')
            self.assertEqual(self.job(ident)['status'], 'running')

    def test_progress_is_visible_only_in_its_bound_scope(self):
        ident = self.submit()
        with worker.owned(self.home, self.state, 'research') as generation:
            service_state.set_task(self.state.db, generation, ident, time.time() + 30, 'private scope observation')
            visible = Toolbox(self.home, self.state, self.owner, 'thread:101.1').status()['workers']
            other_thread = Toolbox(self.home, self.state, self.owner, 'thread:other').status()['workers']
            management = Toolbox(self.home, self.state, self.owner, 'main').status()['workers']
        self.assertIn('private scope observation', str(visible))
        # Another thread scope cannot see it; the authorised management DM may.
        self.assertNotIn('private scope observation', str(other_thread))
        self.assertIsNone(other_thread[0]['current_task'])
        self.assertIn('private scope observation', str(management))

    def test_split_homes_keep_independent_roles_with_one_shared_budget(self):
        ident = self.submit()
        homes = {}
        for role in ('chat', 'research'):
            home = self.home / role
            initialize(home)
            config = self.text + '\n[task_queue]\nrole = ' + json.dumps(role) + '\ndatabase = ' + json.dumps(str(self.state.database)) + '\n'
            (home / 'config.toml').write_text(config)
            state = State(home)
            self.addCleanup(state.db.close)
            homes[role] = (home, state)
        with patch.object(background.native, 'open_server', side_effect=self.fake_server):
            worker.work(*homes['chat'], once=True)
            self.assertEqual(self.job(ident)['status'], 'queued')
            worker.work(*homes['research'], once=True)
        self.assertEqual(self.job(ident)['status'], 'succeeded')
        self.assertEqual([c[0] for c in self.calls], ['research'])
        self.assertEqual(Policy(homes['chat'][1].db).used(utc_day(time.time())), 1)
        with self.assertRaisesRegex(ValueError, 'role'):
            worker.work(*homes['chat'], once=True, role='research')

    def test_receipt_backoff_and_sending_state_cannot_be_overtaken(self):
        ident = self.submit()
        self.process()
        bridge = slack.Bridge(self.home, slack.load_slack_config(read_config(self.home)), 'B1')
        web = Mock()
        web.chat_postMessage.return_value = {'ok': True, 'channel': 'D1', 'ts': '2.1'}
        receipt = self.deliveries(ident)[0]['id']
        outbox.reschedule(self.state.db, receipt, time.time() + 100, 'rate_limited', time.time())
        bridge.deliver_one(self.state, web)
        web.chat_postMessage.assert_not_called()
        self.state.db.execute("UPDATE deliveries SET state='sending',not_before=0 WHERE id=?", (receipt,))
        bridge.deliver_one(self.state, web)
        web.chat_postMessage.assert_not_called()
        outbox.mark_sent(self.state.db, receipt, '2.1', time.time())
        for _ in range(3):
            bridge.deliver_one(self.state, web)
        self.assertEqual(web.chat_postMessage.call_count, 2)
        self.assertIn('running', web.chat_postMessage.call_args_list[0].kwargs['text'])
        self.assertIn('succeeded', web.chat_postMessage.call_args_list[1].kwargs['text'])


@unittest.skipUnless(os.environ.get('VARDNOX_TEST_CODEX'), 'real Codex binary not selected')
class NativeBackgroundTests(unittest.TestCase):
    setUp = BackgroundTests.setUp
    request = BackgroundTests.request
    operation = BackgroundTests.operation
    submit = BackgroundTests.submit
    update = BackgroundTests.update
    job = BackgroundTests.job

    def test_real_cli_background_and_native_cancel(self):
        from test_dot_native import loopback
        endpoint = loopback(self, self.home / 'fixture-profile')
        self.config.write_text(self.text.replace('executable = "codex"', 'executable = ' + json.dumps(os.environ['VARDNOX_TEST_CODEX']))
                               .replace('127.0.0.1:9999', f'127.0.0.1:{endpoint.server_port}'))
        ident = self.submit('real local CLI background')
        # Some Linux hosts use a private bwrap build outside the system PATH.
        bwrap = shutil.which("bwrap") if sys.platform.startswith("linux") else None
        path = str(Path(bwrap).parent) + os.pathsep + os.defpath if bwrap else os.defpath
        env = {'PATH': path, 'HOME': str(self.home), 'VARDNOX_DOT_KEY': 'synthetic-loopback-only'}
        result = subprocess.run([sys.executable, '-B', '-m', 'vardnox', '--home', str(self.home), 'work', '--execute', '--once'],
                                env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.job(ident)['status'], 'succeeded', self.job(ident))
        self.assertEqual(self.job(ident)['result'], endpoint.reply)
        self.assertEqual(len(endpoint.requests), 2)
        usage = Toolbox(self.home, self.state, self.owner, 'thread:101.1').usage(task_id=ident)
        self.assertEqual(usage['reservations'], 1)
        self.assertEqual(usage['upstream']['requests'], 2)
        self.assertEqual(usage['upstream']['observed_input_tokens'], 14)
        self.assertEqual(usage['upstream']['observed_output_tokens'], 6)
        self.assertEqual(usage['upstream']['usage_unknown_requests'], 0)
        cancelled = self.submit('cancel real native execution')
        endpoint.started.clear()
        endpoint.gate = threading.Event()
        self.addCleanup(endpoint.gate.set)
        proc = subprocess.Popen([sys.executable, '-B', '-m', 'vardnox', '--home', str(self.home), 'work', '--role', 'research', '--execute', '--once'],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        self.assertTrue(endpoint.started.wait(10))
        self.update(cancelled, 'cancel')
        self.assertEqual(self.job(cancelled)['status'], 'running')
        stdout, stderr = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0, stdout + stderr)
        self.assertEqual(self.job(cancelled)['status'], 'cancelled', self.job(cancelled))
        self.assertEqual(self.state.db.execute('SELECT closed FROM dot_job_runs WHERE task_id=?', (cancelled,)).fetchone()[0], 1)
        self.assertEqual(len(endpoint.requests), 3)


if __name__ == '__main__':
    unittest.main()
