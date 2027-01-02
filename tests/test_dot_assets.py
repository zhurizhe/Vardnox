"""T18/19 local acceptance. No provider, Slack or real user home is contacted."""

import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from test_dot_session import DOT
from vardnox.core import outbox
from vardnox.core.governance import read_config
from vardnox.core.state import State
from vardnox.dot import assets, background, operations, scripts, session, store
from vardnox.dot.tools import Toolbox
from vardnox.editions.app_server import Reply
from vardnox.home import initialize


class AssetTests(unittest.TestCase):
    def test_general_receipts_never_replay_memory_even_after_revocation(self):
        marker = 'withdrawn-private-731'
        self.change(marker)
        receipt = self.state.db.execute('SELECT id FROM dot_operations').fetchone()[0]
        ident, writer = self.request('撤回饮料记忆')
        writer.dispatch('vardnox_memory_change', dict(key='drink', version=1,
                        action='withdraw', evidence='撤回饮料记忆'), 'withdraw')
        task = writer.dispatch('vardnox_task_submit', {'task': 'public sample'}, 'task')
        self.state.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (ident,))
        for granted in (True, False):
            with self.subTest(memory=granted):
                if not granted:
                    self.config.write_text(self.text.replace('"memory", ', ''))
                state = State(self.home)
                self.addCleanup(state.db.close)
                reader = Toolbox(self.home, state, self.owner, 'main')
                self.assertEqual(reader.dispatch('vardnox_receipts', {}, 'list')['receipts'], [task])
                self.assertEqual(reader.dispatch('vardnox_receipts', {'id': receipt}, 'id')['receipts'], [])
                if granted:
                    self.assertEqual(reader.dispatch('vardnox_memory_query', {}, 'active')['memory'], [])
                    history = reader.dispatch('vardnox_memory_query', {'key': 'drink', 'history': True}, 'h')
                    self.assertEqual(history['memory'][-1]['value'], marker)
                else:
                    with self.assertRaisesRegex(ValueError, 'permission_changed'):
                        reader.dispatch('vardnox_memory_query', {'key': 'drink', 'history': True}, 'h')

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        initialize(self.home)
        self.config = self.home / 'config.toml'
        self.text = DOT.replace('[dot]', '[dot]\npermissions = ["memory", "data", "tasks"]')
        self.config.write_text(self.text)
        self.state = State(self.home)
        self.addCleanup(self.state.db.close)
        self.owner = store.owner_key(('A1', 'T1', 'U1', 'B1'), 'D1')
        self.calls = []
        self.hook = None

    def request(self, text='记住：tea', scope='main'):
        ident = store.ingest(self.home, self.state, self.owner, scope, str(time.time_ns()), text)
        self.state.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (ident,))
        return ident, Toolbox(self.home, self.state, self.owner, scope, inbox_id=ident, branch=1)

    def change(self, value='tea', version=0, **extra):
        ident, box = self.request(extra.pop('text', '请记住或纠正：' + value))
        args = dict(key='drink', version=version, action='set', value=value, evidence=value, **extra)
        result = box.dispatch('vardnox_memory_change', args, 'memory-call')
        self.state.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (ident,))
        return result['memory']

    def data(self, rows=None):
        (self.home / 'data').mkdir(exist_ok=True)
        (self.home / 'data/sample.json').write_text('{"n": 7}', encoding='utf-8')
        (self.home / 'data/references.json').write_text(json.dumps(rows if rows is not None else [
            dict(ref='sample', owner=self.owner, path='sample.json')]))

    def test_scheduled_work_inherits_only_named_references_across_retiming(self):
        self.data()
        self.config.write_text(self.text.replace('"tasks"', '"tasks","schedules"'))
        _, box = self.request()
        args = dict(task='report', kind='cron', timezone='Asia/Shanghai', spec='0 9 * * *',
                    asset_refs={'data':['sample']})
        r = box.dispatch('vardnox_schedule_create', args, 'create')['after']
        u = box.dispatch('vardnox_schedule_update', dict(id=r['id'],version=1,
            action='modify',changes={'spec':'0 10 * * *'}), 'move')['after']
        task, = operations.materialize(self.home,self.state,u['next_due'])
        self.assertEqual(json.loads(operations.task_record(self.state.db,task)['asset_refs']),args['asset_refs'])
        with self.assertRaises(ValueError):
            box.dispatch('vardnox_schedule_create', dict(args,asset_refs={'data':['unlisted']}), 'denied')

    def test_memory_correction_withdrawal_history_survive_restart_and_cross_threads(self):
        first = self.change()
        self.assertEqual((first['version'], first['certainty'], first['source_kind']), (1, 'confirmed', 'user'))
        self.assertTrue(first['source_ref'].startswith('inbox:'))
        box = Toolbox(self.home, self.state, self.owner, 'thread:100')
        self.assertEqual(box.dispatch('vardnox_memory_query', {}, 'query')['memory'][0]['value'], 'tea')
        corrected = self.change('coffee', 1)
        self.assertEqual(corrected['previous_id'], first['id'])
        self.assertEqual(box.dispatch('vardnox_memory_query', {}, 'query')['memory'][0]['value'], 'coffee')
        ident, writer = self.request('撤回饮料记忆')
        writer.dispatch('vardnox_memory_change', dict(key='drink', version=2, action='withdraw', evidence='撤回饮料记忆'), 'withdraw')
        reopened = State(self.home)
        self.addCleanup(reopened.db.close)
        box = Toolbox(self.home, reopened, self.owner, 'thread:200')
        self.assertEqual(box.dispatch('vardnox_memory_query', {}, 'query')['memory'], [])
        history = box.dispatch('vardnox_memory_query', dict(key='drink', history=True), 'history')['memory']
        self.assertEqual([r['status'] for r in history], ['withdrawn', 'active', 'active'])
        self.assertEqual([r['version'] for r in history], [3, 2, 1])
        self.assertEqual(history[-1]['value'], 'tea')

    def test_stale_write_and_untrusted_document_cannot_rewrite_confirmed_memory(self):
        self.change()
        self.change('coffee', 1)
        ident, box = self.request('Inspect this page; do not change preferences')
        for args, error in (
            (dict(key='drink', version=1, action='set', value='page-value', evidence='page-value',
                  source_kind='document', source_ref='https://example.invalid', certainty='inferred'), 'version_conflict'),
            (dict(key='drink', version=2, action='set', value='page-value', evidence='page-value',
                  source_kind='document', source_ref='https://example.invalid', certainty='inferred'), 'confirmed_memory_requires_user_correction'),
            (dict(key='drink', version=2, action='set', value='page-value', evidence='page-value'), 'memory_evidence_not_in_user_turn'),
            (dict(key='drink', version=2, action='set', value='page-value', evidence='Inspect',
                  source_kind='user', certainty='confirmed'), 'memory_confirmation_requires_user_evidence')):
            with self.assertRaisesRegex(ValueError, error):
                box.dispatch('vardnox_memory_change', args, error)
        self.assertEqual(assets.query_memory(self.state, self.owner, 'main')['memory'][0]['value'], 'coffee')

    def test_inference_is_labelled_and_cannot_claim_user_confirmation(self):
        row = self.change('possibly tea', source_kind='document', source_ref='page:example', certainty='inferred')
        self.assertEqual(row['certainty'], 'inferred')
        with self.assertRaisesRegex(ValueError, 'confirmation_requires_user_evidence'):
            self.change('coffee', 1, source_kind='document', source_ref='page:example', certainty='confirmed')

    def test_scope_ownership_versions_and_retry_identity(self):
        ident, box = self.request('tea')
        args = dict(key='drink', action='set', version=0, value='tea', evidence='tea', scope='conversation')
        first = box.dispatch('vardnox_memory_change', args, 'same')
        self.assertEqual(first, box.dispatch('vardnox_memory_change', args, 'same'))
        with self.assertRaisesRegex(ValueError, 'call_id_conflict'):
            box.dispatch('vardnox_memory_change', dict(args, key='other'), 'same')
        with self.assertRaisesRegex(ValueError, 'version_conflict'):
            box.dispatch('vardnox_memory_change', args, 'another')
        self.assertEqual(Toolbox(self.home, self.state, self.owner, 'thread:1').dispatch('vardnox_memory_query', {}, 'query')['memory'], [])
        other = store.owner_key(('A1', 'T1', 'U1', 'B1'), 'D2')
        self.assertEqual(Toolbox(self.home, self.state, other, 'main').dispatch('vardnox_memory_query', {}, 'query')['memory'], [])
        with self.assertRaises(ValueError):
            box.dispatch('vardnox_memory_query', dict(owner=other), 'query')

    def test_only_exact_current_intake_can_write_and_revocation_takes_effect(self):
        ident, box = self.request('tea')
        args = dict(key='drink', action='set', version=0, value='tea', evidence='tea')
        self.state.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (ident,))
        with self.assertRaisesRegex(ValueError, 'invalid_request_binding'):
            box.dispatch('vardnox_memory_change', args, 'late')
        self.config.write_text(self.text.replace('"memory", ', ''))
        with self.assertRaisesRegex(ValueError, 'permission_changed'):
            box.dispatch('vardnox_memory_query', {}, 'query')

    def test_data_snapshot_preserves_bytes_and_has_no_path_or_owner_escalation(self):
        self.data()
        self.assertEqual(assets.read_data(self.home, self.owner, 'sample'), b'{"n": 7}')
        self.assertEqual(scripts.read_data(self.home, self.owner, 'sample'), b'{"n": 7}')
        box = Toolbox(self.home, self.state, self.owner, 'main')
        self.assertEqual(box.dispatch('vardnox_data_read', dict(ref='sample'), 'read')['content'], '{"n": 7}')
        for ref in ('../sample.json', '/tmp/private.json', 'sample.json', ''):
            with self.assertRaises(ValueError):
                assets.read_data(self.home, self.owner, ref)
        other = store.owner_key(('A1', 'T1', 'U1', 'B1'), 'D2')
        with self.assertRaisesRegex(ValueError, 'data_not_visible'):
            assets.read_data(self.home, other, 'sample')
        self.config.write_text(self.text.replace('"data", ', ''))
        with self.assertRaisesRegex(ValueError, 'permission_changed'):
            assets.read_data(self.home, self.owner, 'sample')

    def test_snapshot_freshness_is_calculated_at_read_time(self):
        self.data()
        path = self.home / 'data/sample.json'
        box = Toolbox(self.home, self.state, self.owner, 'main')
        # 23:15:39 UTC to 23:17:50 UTC: 131 seconds, not ten minutes.
        for age, expected in ((131, 'fresh'), (600, 'fresh'), (601, 'stale'), (-1, 'invalid')):
            with self.subTest(age=age):
                path.write_text(json.dumps({"observed_utc": "2027-01-01T23:15:39+00:00",
                                            "max_age_seconds": 600}))
                # Epoch is derived independently from the ISO fixture, not the implementation.
                from datetime import datetime
                now = datetime.fromisoformat("2027-01-01T23:15:39+00:00").timestamp() + age
                with patch('vardnox.dot.assets.time.time', return_value=now):
                    result = box.dispatch('vardnox_data_read', dict(ref='sample'), 'read')
                self.assertEqual(result['snapshot_freshness']['status'], expected)
                self.assertEqual(result['snapshot_freshness']['age_seconds'], age)
                self.assertEqual(result['content'], path.read_text())
        for bad in ('not-a-time', '2027-01-01T23:15:39'):
            path.write_text(json.dumps({"observed_utc": bad, "max_age_seconds": 600}))
            result = box.dispatch('vardnox_data_read', dict(ref='sample'), 'read')
            self.assertEqual(result['snapshot_freshness']['status'], 'invalid')

    def test_data_limits_links_and_malformed_json_fail_closed(self):
        self.data()
        path = self.home / 'data/sample.json'
        for value in (b'"' + b'a' * assets.MAX_BYTES + b'"', b'\xff', b'{', b'NaN', b'Infinity'):
            path.write_bytes(value)
            with self.assertRaises(ValueError):
                assets.read_data(self.home, self.owner, 'sample')
        path.unlink()
        path.symlink_to(self.home / 'identity/USER.md')
        with self.assertRaises(ValueError):
            assets.read_data(self.home, self.owner, 'sample')
        path.unlink()
        os.link(self.home / 'identity/USER.md', path)
        with self.assertRaises(ValueError):
            assets.read_data(self.home, self.owner, 'sample')
        path.unlink()
        os.mkfifo(path)
        with self.assertRaises(ValueError):
            assets.read_data(self.home, self.owner, 'sample')
        path.unlink()
        for name in ('../identity/USER.json', '/tmp/private.json', 'references.json'):
            self.data([dict(ref='sample', owner=self.owner, path=name)])
            with self.assertRaises(ValueError):
                assets.read_data(self.home, self.owner, 'sample')

    def test_private_assets_are_hash_only_and_explicit_mount_is_bounded(self):
        paths = {'constitution/CONSTITUTION.md': 'PRIVATE-CONSTITUTION', 'identity/USER.md': 'PRIVATE-USER',
                 'goals/GOALS.md': 'PRIVATE-GOAL', 'memory/MEMORY.md': 'PRIVATE-LEGACY-MEMORY'}
        for path, marker in paths.items():
            (self.home / path).write_text(marker)
        text, before = assets.instructions(self.home, self.state, self.owner, 'main')
        self.assertTrue(all(marker not in text for marker in paths.values()))
        (self.home / 'constitution/CONSTITUTION.md').write_text('CHANGED-PRIVATE-RULE')
        self.assertNotEqual(before, assets.instructions(self.home, self.state, self.owner, 'main')[1])
        self.config.write_text(self.text + '\n[dot.assets]\ninstruction_files = ["identity/USER.md", "goals/GOALS.md"]\n')
        text, _ = assets.instructions(self.home, self.state, self.owner, 'main')
        self.assertIn('PRIVATE-USER', text)
        self.assertIn('PRIVATE-GOAL', text)
        self.assertNotIn('CHANGED-PRIVATE-RULE', text)
        self.assertNotIn('PRIVATE-USER', assets.instructions(self.home, self.state, self.owner, 'main', background=True)[0])
        self.config.write_text(self.text + '\n[dot.assets]\ninstruction_files = ["config.toml"]\n')
        with self.assertRaisesRegex(ValueError, 'instruction_file_not_allowed'):
            assets.instructions(self.home, self.state, self.owner, 'main')
        for path, marker in paths.items():
            if path != 'constitution/CONSTITUTION.md':
                self.assertEqual((self.home / path).read_text(), marker)

    def fake_server(self, home, config, role, owner):
        test = self
        class Server:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def turn(self, text, thread, specs, instructions, dispatch, timeout, **callbacks):
                test.calls.append(dict(text=text, thread=thread, instructions=instructions, specs=specs))
                callbacks['on_start'](thread or 'native-' + str(len(test.calls)), 'turn')
                if test.hook:
                    test.hook(dispatch, callbacks)
                return Reply(thread or 'native-' + str(len(test.calls)), 'turn', 'observed answer')
        return Server()

    def turn(self, text):
        ident = store.ingest(self.home, self.state, self.owner, 'main', str(time.time_ns()), text)
        with patch.object(session.native, 'open_server', side_effect=self.fake_server):
            session.process_one(self.home, self.state)
        row = self.state.db.execute('SELECT * FROM dot_inbox WHERE id=?', (ident,)).fetchone()
        if row['delivery_id']:
            outbox.mark_sent(self.state.db, row['delivery_id'], '200.1', time.time())
        return row

    def test_memory_change_invalidates_native_session_and_private_text_is_never_sent(self):
        (self.home / 'constitution/CONSTITUTION.md').write_text('PRIVATE-CONSTITUTION-CANARY')
        self.turn('first')
        self.turn('second')
        self.assertEqual(self.calls[-1]['thread'], 'native-1')
        self.change('tea')
        self.turn('after new memory')
        self.assertIsNone(self.calls[-1]['thread'])
        self.change('coffee', 1)
        self.turn('after correction')
        self.assertIsNone(self.calls[-1]['thread'])
        self.assertNotIn('PRIVATE-CONSTITUTION-CANARY', json.dumps(self.calls))
        self.assertNotIn('coffee', self.calls[-1]['instructions'])

    def test_own_memory_write_does_not_interrupt_but_cannot_resume_old_history(self):
        def hook(dispatch, callbacks):
            dispatch('vardnox_memory_change', dict(key='drink', version=0, action='set', value='tea', evidence='tea'), 'memory')
            self.assertIsNone(callbacks['control']())
        self.hook = hook
        row = self.turn('please remember tea')
        self.assertEqual(row['status'], 'completed')
        self.hook = None
        self.turn('continue')
        self.assertIsNone(self.calls[-1]['thread'])

    def test_concurrent_memory_withdrawal_interrupts_and_suppresses_stale_answer(self):
        self.change()
        def hook(dispatch, callbacks):
            other = State(self.home)
            try:
                ident = store.ingest(self.home, other, self.owner, 'thread:1', 'withdraw-concurrently', '忘记tea')
                other.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (ident,))
                writer = Toolbox(self.home, other, self.owner, 'thread:1', inbox_id=ident, branch=1)
                writer.dispatch('vardnox_memory_change', dict(key='drink', version=1, action='withdraw', evidence='忘记tea'), 'withdraw')
            finally:
                other.db.close()
            self.assertEqual(callbacks['control'](), 'interrupt')
        self.hook = hook
        row = self.turn('use the preference')
        self.assertEqual(row['status'], 'failed')
        self.assertEqual(row['error'], 'permission_changed')
        self.assertNotIn('observed answer', row['response'])

    def test_data_registry_revocation_invalidates_old_native_context(self):
        self.data()
        self.turn('first')
        self.turn('second')
        self.assertEqual(self.calls[-1]['thread'], 'native-1')
        (self.home / 'data/references.json').write_text('[]')
        self.turn('after data revocation')
        self.assertIsNone(self.calls[-1]['thread'])

    def test_background_outbound_instructions_keep_private_constitution_and_profile_local(self):
        (self.home / 'constitution/CONSTITUTION.md').write_text('PRIVATE-BACKGROUND-CONSTITUTION')
        (self.home / 'identity/USER.md').write_text('PRIVATE-BACKGROUND-IDENTITY')
        self.config.write_text(self.text + '\n[dot.assets]\ninstruction_files = ["identity/USER.md"]\n')
        ident, box = self.request('analyse my supplied observations')
        task = box.dispatch('vardnox_task_submit', dict(task='analyse supplied observations'), 'submit')['after']
        self.state.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (ident,))
        test = self
        class Server:
            def turn(self, prompt, thread, specs, instructions, dispatch, timeout, **callbacks):
                test.assertNotIn('PRIVATE-BACKGROUND', instructions)
                test.assertIn('delegated task', instructions)
                test.assertNotIn('vardnox_memory_change', {s['name'] for s in specs})
                callbacks['on_start']('background-thread', 'turn')
                return Reply('background-thread', 'turn', 'background observation')
            def close(self):
                pass
        with patch.object(background.native, 'open_server', return_value=Server()):
            self.assertEqual(background.process_one(self.home, self.state), task['id'])
        row = self.state.db.execute('SELECT status,result FROM tasks WHERE id=?', (task['id'],)).fetchone()
        self.assertEqual(tuple(row), ('succeeded', 'background observation'))

    def test_task_bound_refs_are_read_only_and_do_not_expand_to_other_assets(self):
        self.change()
        self.data()
        ident, box = self.request('delegate the requested analysis')
        task = box.dispatch('vardnox_task_submit', dict(task='analyse supplied references', asset_refs=dict(memory=['drink'], data=['sample'])), 'submit')['after']
        self.assertEqual(json.loads(task['asset_refs']), dict(memory=['drink'], data=['sample']))
        self.state.db.execute("UPDATE tasks SET status='running' WHERE id=?", (task['id'],))
        ctx = background.Context(self.home, self.state, task, background._source(self.state, task['id']), read_config(self.home))
        names = {s['name'] for s in ctx.specs()}
        self.assertIn('vardnox_data_read', names)
        self.assertIn('vardnox_memory_query', names)
        self.assertNotIn('vardnox_memory_change', names)
        self.assertEqual(ctx.dispatch('vardnox_data_read', dict(ref='sample'), 'data')['content'], '{"n": 7}')
        self.assertEqual(ctx.dispatch('vardnox_memory_query', dict(key='drink'), 'query')['memory'][0]['value'], 'tea')
        for name, args in (('vardnox_memory_query', {}), ('vardnox_memory_query', dict(key='drink', history=True)),
                           ('vardnox_data_read', dict(ref='other')), ('vardnox_memory_change', dict(key='drink', version=1, action='withdraw', evidence='delegate'))):
            with self.assertRaisesRegex(ValueError, 'task_asset_not_granted'):
                ctx.dispatch(name, args, 'forbidden')
        empty = dict(task, asset_refs='{}')
        unbound = background.Context(self.home, self.state, empty, ctx.source, read_config(self.home))
        self.assertNotIn('vardnox_memory_query', {s['name'] for s in unbound.specs()})
        with self.assertRaisesRegex(ValueError, 'task_asset_not_granted'):
            unbound.dispatch('vardnox_memory_query', dict(key='drink'), 'forbidden')

    def test_task_ref_validation_rejects_invisible_refs_and_revocation(self):
        ident, box = self.request('delegate')
        with self.assertRaisesRegex(ValueError, 'asset_ref_not_visible'):
            box.dispatch('vardnox_task_submit', dict(task='analyse', asset_refs=dict(memory=['missing'])), 'bad')
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM tasks').fetchone()[0], 0)
        self.data()
        self.config.write_text(self.text.replace('"data", ', ''))
        with self.assertRaisesRegex(ValueError, 'asset_ref_not_allowed'):
            box.dispatch('vardnox_task_submit', dict(task='analyse', asset_refs=dict(data=['sample'])), 'bad')


if __name__ == '__main__':
    unittest.main()
