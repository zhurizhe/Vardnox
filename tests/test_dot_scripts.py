"""T16/T17: real Python effects and OS denials, never a simulated sandbox pass."""

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from vardnox.core.state import State
from vardnox.dot import background, operations, scripts, store
from vardnox.dot.tools import Toolbox
from vardnox.editions.app_server import NativeError
from vardnox.home import initialize


class ScriptFixture:
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        initialize(self.home)
        self.config = self.home / 'config.toml'
        self.text = 'execution_enabled = true\ntimeout_seconds = 5\n[dot]\nenabled = true\npermissions = ["tasks", "schedules", "scripts"]\n'
        self.config.write_text(self.text)
        self.state = State(self.home)
        self.addCleanup(self.state.db.close)
        self.owner = store.owner_key(('local',) * 4, 'local')
        self.serial = 0
        self.request()

    def request(self, scope='main'):
        self.serial += 1
        self.inbox = store.local_input(self.home, self.state, 'explicit script delegation', scope=scope, event_id=str(self.serial))
        self.state.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (self.inbox,))
        self.box = Toolbox(self.home, self.state, self.owner, scope, inbox_id=self.inbox, branch=1)

    def call(self, name, args, call=None):
        self.serial += 1
        return self.box.dispatch('vardnox_' + name, args, call or str(self.serial))

    def save(self, code='print("checked")', **extra):
        return self.call('script_save', dict(name='check', description='bounded check', code=code, **extra))['version']

    def validated(self, code='print("checked")', **extra):
        version = self.save(code, **extra)
        result = self.call('script_test', {'version': version})
        self.assertEqual(result['status'], 'succeeded', result)
        self.assertTrue(result['closed'])
        return version

    def submit(self, version, **extra):
        return self.call('task_submit', dict(task='use the tested script', execution_mode='script', script_version=version, **extra))['after']['id']


@unittest.skipUnless(sys.platform.startswith('linux'), 'arbitrary scripts require Linux bwrap; macOS fails closed')
class ScriptTests(ScriptFixture, unittest.TestCase):
    def test_scripts_are_explicit_and_identity_scope_are_not_arguments(self):
        self.config.write_text(self.text.replace(', "scripts"', ''))
        self.request()
        self.assertNotIn('vardnox_script_save', {s['name'] for s in self.box.specs()})
        with self.assertRaises(ValueError):
            self.save()
        self.config.write_text(self.text)
        self.request()
        version = self.save()
        for extra in ({'owner': self.owner}, {'path': '/etc/passwd'}, {'approved': True}):
            with self.assertRaises(ValueError):
                self.call('script_save', dict(name='x', description='x', code='pass', **extra))
        self.request('another-scope')
        with self.assertRaises(ValueError):
            self.call('script_test', {'version': version})

    def test_real_effect_input_version_binding_and_replay_receipt(self):
        code = 'import json\nfrom pathlib import Path\nn = json.loads(Path("../input/input.json").read_text())["n"]\nPath("answer.txt").write_text(str(n * 7))\nprint(n * 7)'
        version = self.save(code, input='{"n": 6}')
        with self.assertRaisesRegex(ValueError, 'untested'):
            self.call('script_run', {'version': version})
        tested = self.call('script_test', {'version': version, 'expected_stdout': '42\n'})
        self.assertEqual(tested['status'], 'succeeded', tested)
        self.assertEqual(tested['stdout'], '42\n')
        receipt = self.call('script_run', {'version': version}, 'exact-retry')
        self.assertEqual(receipt, self.call('script_run', {'version': version}, 'exact-retry'))
        detail = self.call('script_query', {'run_id': receipt['run_id'], 'artifact': 'answer.txt'})
        self.assertEqual(detail['content'], '42')
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM dot_script_runs').fetchone()[0], 2)
        replacement = self.save(code.replace('* 7', '* 8'), input='{"n": 6}')
        self.assertNotEqual(version, replacement)
        with self.assertRaisesRegex(ValueError, 'untested'):
            self.submit(replacement)
        self.assertEqual(self.call('script_run', {'version': version})['stdout'], '42\n')
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM schedules').fetchone()[0], 0)

    def test_failed_assertion_does_not_validate_and_stored_tamper_is_detected(self):
        version = self.save()
        receipt = self.call('script_test', {'version': version, 'expected_stdout': 'wrong'})
        self.assertEqual(receipt['status'], 'failed')
        with self.assertRaisesRegex(ValueError, 'untested'):
            self.submit(version)
        self.state.db.execute('UPDATE dot_script_versions SET code=? WHERE version=?', ('print("tampered")', version))
        with self.assertRaisesRegex(ValueError, 'integrity'):
            self.call('script_test', {'version': version})

    def test_real_os_sandbox_blocks_external_files_environment_network_and_children(self):
        sentinel = self.home / 'private-credential'
        sentinel.write_text('SECRET-MUST-NOT-LEAK')
        escaped = self.home / 'escaped'
        code = f'''import os, socket, subprocess, sys
from pathlib import Path
denials = []
for action in (lambda: Path({str(sentinel)!r}).read_text(),
               lambda: Path({str(escaped)!r}).write_text("escaped"),
               lambda: socket.create_connection(("127.0.0.1", 9), timeout=.1),
               lambda: subprocess.run([sys.executable, "-c", "print(123)"], check=True),
               lambda: os.fork()):
    try:
        action()
    except (OSError, PermissionError):
        denials.append(True)
assert len(denials) == 5, denials
assert "VARDNOX_DOT_KEY" not in os.environ
Path("boundary.txt").write_text("isolated")
print("isolated")
'''
        with patch.dict(os.environ, {'VARDNOX_DOT_KEY': 'SECRET-ENV'}):
            version = self.validated(code)
        self.assertEqual(sentinel.read_text(), 'SECRET-MUST-NOT-LEAK')
        self.assertFalse(escaped.exists())
        self.assertEqual(self.call('script_query', {'version': version})['version']['validated'], True)

    def test_timeout_closes_process_and_preserves_observations(self):
        self.config.write_text(self.text.replace('timeout_seconds = 5', 'timeout_seconds = 1'))
        version = self.save('from pathlib import Path\nimport time\nPath("observed.txt").write_text("before timeout")\nprint("observation", flush=True)\ntime.sleep(20)\nPath("late.txt").write_text("bad")')
        start = time.monotonic()
        receipt = self.call('script_test', {'version': version})
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(receipt['error'], 'timeout', receipt)
        self.assertTrue(receipt['closed'])
        self.assertIn('observation', receipt['stdout'])
        self.assertIn('observed.txt', receipt['artifacts'])
        self.assertNotIn('late.txt', receipt['artifacts'])

    def test_running_permission_revocation_stops_before_late_effect(self):
        version = self.save('from pathlib import Path\nimport time\nPath("started").write_text("yes")\ntime.sleep(4)\nPath("late").write_text("bad")')
        def revoke():
            end = time.monotonic() + 5
            while time.monotonic() < end:
                if list((self.home / 'dot-scripts').glob('runs/*/output/started')):
                    self.config.write_text(self.text.replace(', "scripts"', ''))
                    return
                time.sleep(.01)
        thread = threading.Thread(target=revoke)
        thread.start()
        try:
            with self.assertRaises(NativeError):
                self.call('script_test', {'version': version})
        finally:
            thread.join(6)
        row = self.state.db.execute('SELECT receipt FROM dot_script_runs').fetchone()
        receipt = json.loads(row[0])
        self.assertTrue(receipt['closed'])
        self.assertEqual(receipt['error'], 'permission_changed')
        self.assertNotIn('late', receipt['artifacts'])

    def test_pure_script_background_zero_model_and_no_write_lock(self):
        version = self.validated()
        ident = self.submit(version)
        original = scripts.launch
        def launch(*args, **kwargs):
            self.assertFalse(self.state.db.in_transaction)
            return original(*args, **kwargs)
        with patch.object(scripts, 'launch', side_effect=launch), patch.object(background, 'run_native', side_effect=AssertionError('unexpected model')):
            self.assertEqual(background.process_one(self.home, self.state), ident)
        job = operations.task_record(self.state.db, ident)
        self.assertEqual(job['status'], 'succeeded', job)
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM call_attempts').fetchone()[0], 0)
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM dot_attempts').fetchone()[0], 0)

    def test_dynamic_data_snapshot_and_exception_analysis_preserve_data_without_replay(self):
        code = 'import json\nfrom pathlib import Path\nv=json.loads(Path("../input/input.json").read_text())["n"]\nPath("result.json").write_text(json.dumps({"n":v,"needs_analysis":v<0}))\nprint(v)'
        with patch('vardnox.dot.scripts.read_data', return_value=b'{"n": 1}'):
            version = self.validated(code, data_ref='measurements')
        ident = self.submit(version, on_exception=True)
        def unavailable(ctx, **kwargs):
            runs = self.state.db.execute('SELECT receipt FROM dot_script_runs ORDER BY id').fetchall()
            self.assertEqual(len(runs), 2)
            self.assertIn('-4', runs[-1][0])
            self.assertNotIn('vardnox_script_run', {s['name'] for s in ctx.specs()})
            raise NativeError('harness_unavailable')
        with patch('vardnox.dot.scripts.read_data', return_value=b'{"n": -4}'), patch.object(background, 'run_native', side_effect=unavailable):
            background.process_one(self.home, self.state)
        job = operations.task_record(self.state.db, ident)
        self.assertEqual(job['status'], 'failed')
        self.assertEqual(job['error_code'], 'harness_unavailable')
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM dot_script_runs').fetchone()[0], 2)
        self.assertIsNone(background.process_one(self.home, self.state))

    def test_background_harness_gets_only_explicit_task_workspace(self):
        first = self.call('task_submit', {'task': 'write isolated script', 'allow_scripts': True})['after']['id']
        second = self.call('task_submit', {'task': 'no scripts'})['after']['id']
        source = background._source(self.state, first)
        config = __import__('vardnox.core.governance', fromlist=['read_config']).read_config(self.home)
        self.state.db.execute("UPDATE tasks SET status='running' WHERE id=?", (first,))
        ctx = background.Context(self.home, self.state, operations.task_record(self.state.db, first), source, config)
        self.assertIn('vardnox_script_save', {s['name'] for s in ctx.specs()})
        self.assertNotIn('vardnox_task_submit', {s['name'] for s in ctx.specs()})
        ctx2 = background.Context(self.home, self.state, operations.task_record(self.state.db, second), source, config)
        self.assertNotIn('vardnox_script_save', {s['name'] for s in ctx2.specs()})
        version = self.save()
        with self.assertRaises(ValueError):
            ctx.dispatch('vardnox_script_test', {'version': version}, 'deny-other-workspace')

    def test_scheduled_binding_normal_windows_skip_model_and_notify_only_changes(self):
        code = 'import json\nfrom pathlib import Path\nn=json.loads(Path("../input/input.json").read_text())["n"]\nprint(n)'
        with patch.object(scripts, 'read_data', return_value=b'{"n": 7}'):
            version = self.validated(code, data_ref='sample')
        rule = self.call('schedule_create', dict(task='inspect sample', kind='cron', spec='* * * * *', timezone='UTC',
                         execution_mode='script', script_version=version, on_exception=True, notify='changes'))['after']
        jobs = []
        with patch.object(background, 'run_native', side_effect=AssertionError('normal windows cannot wake a model')):
            for value in (7, 7, 8):
                self.state.db.execute('UPDATE schedules SET next_due=? WHERE id=?', (time.time() - 1, rule['id']))
                with patch.object(scripts, 'read_data', return_value=json.dumps({'n': value}).encode()):
                    ident = background.process_one(self.home, self.state)
                jobs.append(ident)
                job = operations.task_record(self.state.db, ident)
                self.assertEqual(job['status'], 'succeeded', job)
                self.assertEqual(job['script_version'], version)
                self.assertTrue(job['on_exception'])
        counts = [self.state.db.execute('SELECT count(*) FROM deliveries WHERE task_id=?', (i,)).fetchone()[0] for i in jobs]
        self.assertEqual(counts, [1, 0, 1])
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM call_attempts').fetchone()[0], 0)

    def test_running_background_cancellation_confirms_stop_and_keeps_prior_effect(self):
        code = 'import json,time\nfrom pathlib import Path\nPath("started").write_text("observed")\nif json.loads(Path("../input/input.json").read_text())["wait"]: time.sleep(4)\nPath("after").write_text("finished")'
        with patch.object(scripts, 'read_data', return_value=b'{"wait":false}'):
            version = self.validated(code, data_ref='cancel-gate')
        ident = self.submit(version)
        def cancel():
            end = time.monotonic() + 5
            while time.monotonic() < end:
                if (self.home / 'dot-scripts/runs/2/output/started').exists():
                    separate = State(self.home)
                    try:
                        with separate.write_transaction():
                            separate.db.execute('UPDATE dot_task_meta SET cancel_requested=1 WHERE task_id=?', (ident,))
                    finally:
                        separate.db.close()
                    return
                time.sleep(.01)
        thread = threading.Thread(target=cancel)
        thread.start()
        try:
            with patch.object(scripts, 'read_data', return_value=b'{"wait":true}'):
                background.process_one(self.home, self.state)
        finally:
            thread.join(6)
        job = operations.task_record(self.state.db, ident)
        self.assertEqual(job['status'], 'cancelled', job)
        self.assertTrue(job['process_closed'])
        receipt = self.call('script_query', {'run_id': 2})['run']
        self.assertIn('started', receipt['artifacts'])
        self.assertNotIn('after', receipt['artifacts'])

    def test_disabled_revoked_and_pending_cancel_run_no_new_process(self):
        version = self.validated()
        ident = self.submit(version)
        before = self.state.db.execute('SELECT count(*) FROM dot_script_runs').fetchone()[0]
        for config in (self.text.replace('execution_enabled = true', 'execution_enabled = false'),
                       self.text.replace(', "scripts"', '')):
            self.config.write_text(config)
            with patch.object(scripts, 'launch', side_effect=AssertionError('revoked execution')):
                background.process_one(self.home, self.state)
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM dot_script_runs').fetchone()[0], before)
        self.config.write_text(self.text)
        self.request()
        cancelled = self.submit(version)
        self.call('task_update', dict(id=cancelled, version=1, action='cancel'))
        with patch.object(scripts, 'launch', side_effect=AssertionError('cancelled execution')):
            background.process_one(self.home, self.state)
        self.assertEqual(operations.task_record(self.state.db, cancelled)['status'], 'cancelled')

    def test_output_and_artifact_limits_leave_no_running_process(self):
        for code, expected in (('while True: print("x" * 8192, flush=True)', 'output_limit'),
                               ('from pathlib import Path\nfor n in range(1000): Path(str(n)).mkdir()', 'artifact_limit')):
            version = self.save(code)
            receipt = self.call('script_test', {'version': version})
            self.assertEqual(receipt['status'], 'failed', receipt)
            self.assertEqual(receipt['error'], expected, receipt)
            self.assertTrue(receipt['closed'])
            self.assertLessEqual(len(receipt['stdout'].encode()), scripts.MAX_OUTPUT)

    def test_unconfirmed_process_closure_blocks_following_background_work(self):
        version = self.validated()
        first = self.submit(version)
        self.request()
        second = self.submit(version)
        real_stop = scripts.stop_group
        def uncertain(proc):
            self.assertTrue(real_stop(proc))
            return False
        with patch.object(scripts, 'stop_group', side_effect=uncertain):
            background.process_one(self.home, self.state)
        self.assertEqual(operations.task_record(self.state.db, first)['status'], 'needs_review')
        self.assertFalse(operations.task_record(self.state.db, first)['process_closed'])
        self.assertIsNone(background.process_one(self.home, self.state))
        self.assertEqual(operations.task_record(self.state.db, second)['status'], 'queued')

    def test_input_source_code_and_links_cannot_bypass_workspace(self):
        sentinel = self.home / 'outside'
        sentinel.write_text('private')
        code = f'''from pathlib import Path
for name in ("../input/input.json", "../source/script.py"):
    try:
        Path(name).write_text("changed")
    except OSError:
        pass
    else:
        raise AssertionError("immutable file changed")
Path("link").symlink_to({str(sentinel)!r})
try:
    Path("link").read_text()
except OSError:
    pass
else:
    raise AssertionError("read outside through link")
print("safe")
'''
        version = self.validated(code)
        receipt = self.call('script_run', {'version': version})
        self.assertNotIn('link', receipt['artifacts'])
        with self.assertRaises(ValueError):
            self.call('script_query', {'run_id': receipt['run_id'], 'artifact': '../outside'})
        self.assertEqual(sentinel.read_text(), 'private')

    def test_memory_limit_enforces_a_real_resident_allocation(self):
        version = self.save('import time\nx = bytearray(300 * 1024 * 1024)\ntime.sleep(4)\nprint("escaped limit")')
        receipt = self.call('script_test', {'version': version})
        self.assertEqual(receipt['status'], 'failed', receipt)
        self.assertTrue(receipt['closed'])
        self.assertNotIn('escaped limit', receipt['stdout'])
        self.assertIn('MemoryError', receipt['stderr'])

    def test_foreground_interrupt_stops_script_and_retains_receipt(self):
        version = self.save('from pathlib import Path\nimport time\nPath("started").write_text("yes")\ntime.sleep(4)\nPath("late").write_text("bad")')
        def interrupt():
            end = time.monotonic() + 5
            while time.monotonic() < end:
                if (self.home / 'dot-scripts/runs/1/output/started').exists():
                    separate = State(self.home)
                    try:
                        store.local_input(self.home, separate, '中断', event_id='stop-script')
                    finally:
                        separate.db.close()
                    return
                time.sleep(.01)
        thread = threading.Thread(target=interrupt)
        thread.start()
        try:
            with self.assertRaisesRegex(NativeError, 'interrupted'):
                self.call('script_test', {'version': version})
        finally:
            thread.join(6)
        receipt = json.loads(self.state.db.execute('SELECT receipt FROM dot_script_runs').fetchone()[0])
        self.assertTrue(receipt['closed'])
        self.assertNotIn('late', receipt['artifacts'])

    def test_interrupted_receipt_is_never_blindly_replayed(self):
        version = self.validated()
        original = scripts.launch
        def crash(*args, **kwargs):
            original(*args, **kwargs)
            raise KeyboardInterrupt()
        with patch.object(scripts, 'launch', side_effect=crash), self.assertRaises(KeyboardInterrupt):
            self.call('script_run', {'version': version}, 'uncertain-call')
        with patch.object(scripts, 'launch', side_effect=AssertionError('must not replay')), self.assertRaisesRegex(NativeError, 'needs_review'):
            self.call('script_run', {'version': version}, 'uncertain-call')
        self.assertEqual(self.state.db.execute('SELECT count(*) FROM dot_script_runs').fetchone()[0], 2)


class ScriptManagementTests(ScriptFixture, unittest.TestCase):
    test_scripts_are_explicit_and_identity_scope_are_not_arguments = ScriptTests.test_scripts_are_explicit_and_identity_scope_are_not_arguments
    test_background_harness_gets_only_explicit_task_workspace = ScriptTests.test_background_harness_gets_only_explicit_task_workspace

    def test_macos_rejects_before_any_script_process_and_cannot_validate(self):
        version = self.save('print("must not execute")')
        with patch.object(sys, 'platform', 'darwin'), patch.object(scripts.subprocess, 'Popen', side_effect=AssertionError('unsafe process')):
            receipt = self.call('script_test', {'version': version})
        self.assertEqual(receipt['status'], 'failed')
        self.assertEqual(receipt['error'], 'isolation_unavailable')
        self.assertTrue(receipt['closed'])
        self.assertEqual(receipt['stdout'], '')
        self.assertFalse(self.call('script_query', {'version': version})['version']['validated'])
        with self.assertRaisesRegex(ValueError, 'untested'):
            self.submit(version)

    def test_immutable_export_and_data_reference_boundary(self):
        version = self.save('print(42)', input='{"n":6}')
        exported = self.call('script_query', {'version': version})['version']
        self.assertEqual(exported['code'], 'print(42)')
        self.assertEqual(json.loads(exported['input']), {'n': 6})
        self.assertEqual(exported['origin_inbox'], self.inbox)
        self.assertEqual(exported['owner'], self.owner)
        self.assertEqual(exported['scope'], 'main')
        for ref in ('/etc/passwd', '../outside', 'bad/name'):
            with self.assertRaises(ValueError):
                self.save(data_ref=ref)
        with self.assertRaises(ValueError):
            self.save(input='{}', data_ref='named')


if __name__ == '__main__':
    unittest.main()
