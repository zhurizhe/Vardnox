"""T20/T25/T26 offline: synthetic stopped homes, no provider or Slack calls."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from vardnox.core import outbox, service_state
from vardnox.core.policy import PolicyConfig
from vardnox.core.state import State
from vardnox.dot import background, budget, portable, scripts, store
from vardnox.home import initialize


class PortableTests(unittest.TestCase):
    def test_migrated_sending_history_is_untouched_by_slack_startup(self):
        from vardnox import slack
        state, _, _ = self.legacy()
        state.db.execute("UPDATE deliveries SET state='sending'")
        portable.transfer(self.source, self.destination, mode='migrate')
        target = State(self.destination)
        self.addCleanup(target.db.close)
        before = dict(target.db.execute('SELECT * FROM deliveries').fetchone())
        store.local_input(self.destination, target, '状态')
        target.db.execute("UPDATE deliveries SET state='sending' WHERE category='dot'")
        slack._prepare(target)
        slack._prepare(target)
        self.assertEqual(dict(target.db.execute('SELECT * FROM deliveries WHERE id=?', (before['id'],)).fetchone()), before)
        self.assertEqual(target.db.execute("SELECT state FROM deliveries WHERE category='dot'").fetchone()[0], 'unconfirmed')

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = self.root / 'source'
        initialize(self.source)
        self.destination = self.root / 'elsewhere'
        self.owner = store.owner_key(('local',) * 4, 'local')

    def legacy(self):
        state = State(self.source)
        self.addCleanup(state.db.close)
        task = state.enqueue('historical task', 1234)
        schedule = state.add_schedule('old recurring', 'every', '60', 2345)
        state.db.execute('UPDATE schedules SET failure_count=9 WHERE id=?', (schedule,))
        state.db.execute('''INSERT INTO delegation_rules
            (id,owner,binding,goal_text,timezone,kind,spec,next_due,notify_conditions,limits,created,updated)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
            (schedule, self.owner, 'old-binding', 'other rule', 'Asia/Shanghai', 'cron', '0 9 * * *', 3456,
             '{"catch_up":"skip"}', '{"calls":2}', 1, 1))
        state.db.execute("INSERT INTO run_baselines VALUES('baseline','{\"old\":1}',100,200,300)")
        state.db.execute("INSERT INTO saved_plans(owner,name,goal_text,plan,version,created,updated) VALUES(?,'old','old goal','{\"steps\":[]}',3,1,1)", (self.owner,))
        state.db.execute("INSERT INTO plans(goal_id,revision,plan,created) VALUES(1,2,'{\"revision\":2}',1)")
        state.db.execute("""INSERT INTO approvals(task_id,channel,user_id,candidate_alias,
            candidate_fingerprint,reason,context_scope,fee_info,created_at,expires_at)
            VALUES(?,'Dold','u','old-candidate','fingerprint','paid fallback','main','unknown',1,9999999999)""", (task,))
        state.db.execute("""INSERT INTO quota_pools(pool_key,reserved_requests,reserved_amount,used_requests,updated)
            VALUES('old-pool',1,100,2,1)""")
        state.db.execute("""INSERT INTO transport_requests(request_id,task_id,candidate_alias,provider,model,
            pool_key,wire_api,idempotency_key,phase,reserved_amount,created,updated)
            VALUES('in-doubt',?,'old-candidate','test','test','old-pool','responses','same-key','sent',100,1,1)""", (task,))
        state.policy.charge_day('2000-01-02')
        state.db.execute("INSERT INTO call_attempts(task_id,day,charged_at,outcome) VALUES(?,'2000-01-02',1,'started')", (task,))
        delivery = outbox.create_delivery(state.db, task_id=task, event_id='old-event', binding=('a','t','u','b'),
            channel='Dold', thread_ts='thread', category='terminal', payload='old result', now=1)
        outbox.mark_unconfirmed(state.db, delivery, 'timeout', 2)
        return state, task, schedule

    def dot(self):
        (self.source / 'config.toml').write_text('execution_enabled = true\n[dot]\nenabled=true\npermissions=["tasks","schedules","scripts","memory"]\n')
        state = State(self.source)
        self.addCleanup(state.db.close)
        ident = store.local_input(self.source, state, 'synthetic task request')
        state.db.execute("UPDATE dot_sessions SET thread='SECRET-NATIVE-SESSION' WHERE owner=?", (self.owner,))
        task = state.enqueue('portable task', 1000)
        state.db.execute("UPDATE tasks SET result='PRIVATE-DATA-RESULT',conv_key='native-context' WHERE id=?", (task,))
        schedule = state.add_schedule('portable schedule', 'cron', '0 9 * * *', 123456)
        state.db.execute('INSERT INTO dot_task_meta(task_id,origin_inbox,allow_scripts,asset_refs) VALUES(?,?,1,?)',
                         (task, ident, '{"data":["dataset"]}'))
        state.db.execute('INSERT INTO dot_schedule_meta(schedule_id,timezone,catch_up,origin_inbox) VALUES(?,?,?,?)',
                         (schedule, 'Asia/Shanghai', 'skip', ident))
        state.db.execute('INSERT INTO dot_owners VALUES(?,?,?,?)', ('task', task, self.owner, 'main'))
        state.db.execute('INSERT INTO dot_owners VALUES(?,?,?,?)', ('schedule', schedule, self.owner, 'main'))
        state.db.execute('''INSERT INTO dot_memory_versions
            (owner,scope,key,version,value,status,certainty,source_kind,source_ref,evidence,origin_inbox,created)
            VALUES(?, '*','preference',1,'old','active','confirmed','user','inbox:1','old',?,1)''', (self.owner, ident))
        state.db.execute('''INSERT INTO dot_memory_versions
            (owner,scope,key,version,value,status,certainty,source_kind,source_ref,evidence,origin_inbox,previous_id,created)
            VALUES(?, '*','preference',2,NULL,'withdrawn','confirmed','user','inbox:1','withdraw',?,1,2)''', (self.owner, ident))
        content = dict(owner=self.owner, scope='main', task_id=None, name='sample', description='test only',
                       code='print("safe")', input='{"private":"INLINE-DATA"}', data_ref=None)
        version = scripts._digest(scripts._json(content))
        state.db.execute('''INSERT INTO dot_script_versions
            (version,owner,scope,task_id,name,description,code,input,data_ref,digest,origin_inbox,created,validated_run)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (version, *content.values(), version, ident, 1, 77))
        state.db.execute('UPDATE dot_task_meta SET script_version=? WHERE task_id=?', (version, task))
        (self.source / 'data').mkdir()
        (self.source / 'data/references.json').write_text(json.dumps([
            dict(ref='dataset', owner=self.owner, path='private.json'),
            dict(ref='missing', owner=self.owner, path='absent.json')]))
        (self.source / 'data/private.json').write_text('DATA-BODY-MUST-NOT-COPY')
        (self.source / 'credentials').write_text('CREDENTIAL-MUST-NOT-COPY')
        (self.source / 'runtime/native.json').write_text('NATIVE-FILE-MUST-NOT-COPY')
        (self.source / 'skills/sample').mkdir()
        (self.source / 'skills/sample/SKILL.md').write_text('Tool description with provenance.')
        return state, task, schedule, version

    def digest(self):
        return hashlib.sha256((self.source / 'tasks/state.sqlite3').read_bytes()).hexdigest()

    def test_v7_migration_preserves_all_records_and_number_spaces_without_replay(self):
        state, task, schedule = self.legacy()
        before = self.digest()
        report = portable.transfer(self.source, self.destination, mode='migrate')
        self.assertEqual(self.digest(), before)
        self.assertEqual(state.db.execute('PRAGMA user_version').fetchone()[0], 7)
        target = State(self.destination)
        self.addCleanup(target.db.close)
        self.assertEqual(target.db.execute('PRAGMA user_version').fetchone()[0], 10)
        self.assertEqual(target.db.execute('SELECT next_due FROM schedules WHERE id=?', (schedule,)).fetchone()[0], 2345)
        self.assertEqual(target.db.execute('SELECT next_due FROM delegation_rules WHERE id=?', (schedule,)).fetchone()[0], 3456)
        self.assertEqual(report['unmapped_schedules'], [dict(kind='schedules', id=schedule), dict(kind='delegation_rules', id=schedule)])
        self.assertEqual(target.db.execute('SELECT status FROM tasks WHERE id=?', (task,)).fetchone()[0], 'queued')
        self.assertEqual(target.db.execute('SELECT count(*) FROM dot_task_meta').fetchone()[0], 0)
        self.assertEqual(target.db.execute('SELECT state FROM deliveries').fetchone()[0], 'unconfirmed')
        self.assertEqual(target.policy.used('2000-01-02'), 1)
        self.assertEqual(target.db.execute('SELECT status FROM approvals').fetchone()[0], 'pending')
        self.assertEqual(target.db.execute('SELECT version FROM saved_plans').fetchone()[0], 3)
        self.assertEqual(target.db.execute('SELECT revision FROM plans').fetchone()[0], 2)
        self.assertEqual(target.db.execute('SELECT reserved_requests,reserved_amount FROM quota_pools').fetchone()[:], (1, 100))
        self.assertEqual(target.db.execute('SELECT request_id,phase,reserved_amount FROM transport_requests').fetchone()[:], ('in-doubt', 'sent', 100))
        config = tomllib.loads((self.destination / 'config.toml').read_text())
        self.assertFalse(config['execution_enabled'])
        self.assertEqual(config['dot']['permissions'], [])
        self.assertIsNone(background.process_one(self.destination, target))
        for sql in ('UPDATE tasks SET status="queued"', 'DELETE FROM schedules', 'UPDATE delegation_rules SET enabled=0',
                    'DELETE FROM run_baselines', 'UPDATE deliveries SET state="pending"'):
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'read-only'):
                target.db.execute(sql)
        # Old high-failure schedules must not block fresh Dot's shared budget.
        inbox = store.local_input(self.destination, target, 'new request')
        self.assertGreater(budget.reserve(target, config, inbox_id=inbox), 0)
        self.assertEqual(target.db.execute('SELECT failure_count FROM schedules').fetchone()[0], 9)
        with patch('vardnox.core.state.CURRENT_SCHEMA', 7):
            with self.assertRaisesRegex(RuntimeError, 'newer'):
                State(self.destination)

    def test_portable_assets_are_inert_and_do_not_carry_secrets_or_validation(self):
        state, task, schedule, version = self.dot()
        before = self.digest()
        report = portable.transfer(self.source, self.destination, mode='copy')
        self.assertEqual(before, self.digest())
        target = State(self.destination)
        self.addCleanup(target.db.close)
        for table in ('dot_sessions', 'dot_inbox', 'dot_approvals', 'dot_attempts', 'dot_script_runs', 'deliveries', 'call_attempts'):
            self.assertEqual(target.db.execute('SELECT count(*) FROM ' + table).fetchone()[0], 0, table)
        row = target.db.execute('SELECT * FROM tasks WHERE id=?', (task,)).fetchone()
        self.assertEqual(row['status'], 'needs_review')
        self.assertIsNone(row['result'])
        self.assertIsNone(row['conv_key'])
        self.assertEqual(target.db.execute('SELECT enabled,next_due FROM schedules').fetchone()[:], (0, 123456))
        self.assertEqual(target.db.execute('SELECT status,catch_up,timezone FROM dot_schedule_meta').fetchone()[:], ('paused','skip','Asia/Shanghai'))
        self.assertEqual(target.db.execute('SELECT allow_scripts,asset_refs FROM dot_task_meta').fetchone()[:], (0, '{}'))
        self.assertEqual(target.db.execute('SELECT version,status,value,source_ref FROM dot_memory_versions ORDER BY version DESC').fetchone()[:], (2,'withdrawn',None,'inbox:1'))
        imported = report['script_versions'][version]
        self.assertNotEqual(imported, version)
        script = scripts.version_record(target.db, self.owner, 'main', imported)
        self.assertIsNone(script['input'])
        self.assertIsNone(script['validated_run'])
        with self.assertRaisesRegex(ValueError, 'untested'):
            scripts.version_record(target.db, self.owner, 'main', imported, tested=True)
        self.assertEqual((self.destination / 'skills/sample/SKILL.md').read_text(), 'Tool description with provenance.')
        for path in ('credentials', 'runtime/native.json', 'data/private.json', 'data/absent.json'):
            self.assertFalse((self.destination / path).exists())
        self.assertEqual([r['status'] for r in report['data']], ['missing_in_destination'] * 2)
        self.assertTrue(any('Native sessions' in s for s in report['warnings']))
        self.assertFalse(tomllib.loads((self.destination / 'config.toml').read_text())['execution_enabled'])
        self.assertIsNone(background.process_one(self.destination, target))
        old_origin = target.db.execute('SELECT origin_inbox FROM dot_task_meta').fetchone()[0]
        fresh = store.local_input(self.destination, target, 'fresh request')
        self.assertGreater(fresh, old_origin)
        self.assertIsNone(target.db.execute('SELECT id FROM dot_inbox WHERE id=?', (old_origin,)).fetchone())

    def test_atomic_publication_refuses_even_an_empty_destination(self):
        staged = self.root / 'staged'
        staged.mkdir()
        (staged / 'proof').write_text('new')
        self.destination.mkdir()
        with self.assertRaises(FileExistsError):
            portable._publish(staged, self.destination)
        self.assertEqual(list(self.destination.iterdir()), [])
        self.assertTrue((staged / 'proof').is_file())

    def test_active_lock_or_writer_or_live_service_blocks_before_publication(self):
        state, _, _ = self.legacy()
        for name in ('runtime/worker.lock', 'runtime/slack.lock', 'tasks/worker-chat.lock', 'tasks/worker-research.lock'):
            with (self.source / name).open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(ValueError, 'Stop all'):
                    portable.transfer(self.source, self.destination, mode='migrate')
            self.assertFalse(self.destination.exists())
        state.db.execute('BEGIN IMMEDIATE')
        try:
            with self.assertRaisesRegex(ValueError, 'active writer'):
                portable.transfer(self.source, self.destination, mode='migrate')
        finally:
            state.db.rollback()
        service_state.record(state.db, 'bridge', 'g', pid=os.getpid())
        with self.assertRaisesRegex(ValueError, 'still running'):
            portable.transfer(self.source, self.destination, mode='migrate')
        self.assertFalse(self.destination.exists())

    def test_failure_cleans_staging_and_retry_leaves_source_untouched(self):
        self.legacy()
        before = self.digest()
        original = State.__init__
        def interrupt(instance, *args, **kwargs):
            if kwargs.get('dot_migrate'):
                raise RuntimeError('simulated migration interruption')
            return original(instance, *args, **kwargs)
        with patch.object(State, '__init__', interrupt):
            with self.assertRaisesRegex(RuntimeError, 'interruption'):
                portable.transfer(self.source, self.destination, mode='migrate')
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.root.glob('.dot-transfer-*')), [])
        self.assertEqual(self.digest(), before)
        portable.transfer(self.source, self.destination, mode='migrate')
        self.assertEqual(self.digest(), before)

    def test_refuses_overlap_overwrite_symlink_assets_and_shared_queue(self):
        self.legacy()
        for destination in (self.source, self.source / 'nested', self.root):
            with self.assertRaises(ValueError):
                portable.transfer(self.source, destination, mode='migrate')
        self.destination.mkdir()
        with self.assertRaisesRegex(ValueError, 'overwrite'):
            portable.transfer(self.source, self.destination, mode='migrate')
        self.destination.rmdir()
        secret = self.root / 'private.md'
        secret.write_text('secret')
        (self.source / 'identity/leak.md').symlink_to(secret)
        with self.assertRaises(ValueError):
            portable.transfer(self.source, self.destination, mode='migrate')
        self.assertFalse(self.destination.exists())
        (self.source / 'identity/leak.md').unlink()
        with (self.source / 'config.toml').open('a') as f:
            f.write('\n[task_queue]\nrole="chat"\ndatabase="/not-used"\n')
        with self.assertRaisesRegex(ValueError, 'Shared task_queue'):
            portable.transfer(self.source, self.destination, mode='migrate')

    def test_freeze_after_new_effect_retains_new_results_charge_and_delivery(self):
        self.legacy()
        portable.transfer(self.source, self.destination, mode='migrate')
        target = State(self.destination)
        task = target.enqueue('new post-cutover effect', 9999)
        target.db.execute("UPDATE tasks SET status='succeeded',result='verified new result' WHERE id=?", (task,))
        target.policy.charge_day('2030-01-03')
        delivery = outbox.create_delivery(target.db, task_id=task, event_id='new', binding=('a','t','u','b'),
            channel='Dnew', thread_ts='new', category='dot', payload='new effect', now=3)
        outbox.mark_sent(target.db, delivery, 'remote-proof', 4)
        target.db.close()
        report = portable.freeze(self.destination)
        current = State(self.destination, migrate=False)
        self.addCleanup(current.db.close)
        self.assertEqual(current.db.execute('SELECT result FROM tasks WHERE id=?', (task,)).fetchone()[0], 'verified new result')
        self.assertEqual(current.policy.used('2030-01-03'), 1)
        self.assertEqual(current.db.execute('SELECT remote_ts FROM deliveries WHERE id=?', (delivery,)).fetchone()[0], 'remote-proof')
        self.assertEqual(report['inventory'], portable._inventory(current.db))
        self.assertTrue(current.status(task))
        for sql in ('DELETE FROM tasks', "INSERT INTO policy_days(day) VALUES('2030-01-04')", 'UPDATE deliveries SET state="pending"'):
            with self.assertRaises(sqlite3.IntegrityError):
                current.db.execute(sql)
        self.assertFalse(tomllib.loads((self.destination / 'config.toml').read_text())['execution_enabled'])
        portable.freeze(self.destination)  # Repeating freeze cannot restore an old snapshot.
        self.assertEqual(current.db.execute('SELECT count(*) FROM tasks WHERE id=?', (task,)).fetchone()[0], 1)

    def test_cli_migration_and_freeze_are_offline_and_report_manifests(self):
        import subprocess
        import sys
        self.legacy()
        def command(*args):
            run = subprocess.run([sys.executable, '-B', '-m', 'vardnox.dot.portable', *map(str, args)],
                capture_output=True, text=True, timeout=15)
            self.assertEqual(run.returncode, 0, run.stderr)
            return json.loads(run.stdout)
        self.assertEqual(command('migrate', self.source, self.destination)['source_schema'], 7)
        self.assertTrue((self.destination / 'portability.json').is_file())
        self.assertEqual(command('freeze', self.destination)['mode'], 'frozen')
        self.assertTrue((self.destination / 'portability-freeze.json').is_file())

    def test_v7_policy_still_pauses_legacy_schedule(self):
        state, _, _ = self.legacy()
        state.policy.configure(PolicyConfig(), 1234)
        self.assertEqual(state.db.execute('SELECT enabled,auto_pause_reason FROM schedules').fetchone()[:], (0, 'consecutive_failures'))


if __name__ == '__main__':
    unittest.main()
