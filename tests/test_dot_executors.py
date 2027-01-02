"""Offline protocol tests for OS-level executor isolation (no real OS users)."""

import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_dot_session import DOT
from vardnox.core.state import State
from vardnox.dot import background, executors, management, operations, session, store
from vardnox.dot.tools import Toolbox
from vardnox.editions.app_server import NativeError, Reply


class ExecutorIsolationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        from vardnox.home import initialize
        initialize(self.home)
        self.chat_sock = str(self.root / 'chat.sock')
        self.research_sock = str(self.root / 'research.sock')
        self.config_path = self.home / 'config.toml'
        self.config_path.write_text(DOT.replace('[dot]', '[dot]\npermissions = ["tasks", "schedules"]') + f'''
[dot.executors]
enabled = true
chat_socket = "{self.chat_sock}"
research_socket = "{self.research_sock}"
chat_user = "fakechat"
research_user = "fakeresearch"
''')
        self.enterContext(patch('vardnox.dot.executors.pwd.getpwnam', side_effect=self.fake_pwd))
        self.enterContext(patch('vardnox.dot.executors._peer_uid', side_effect=self.fake_peer))
        self.state = State(self.home)
        self.addCleanup(self.state.db.close)
        self.owner = store.owner_key(('A1', 'T1', 'U1', 'B1'), 'D1')
        self.counter = 0

    def fake_pwd(self, name):
        uids = {'fakechat': 1001, 'fakeresearch': 1002}
        if name not in uids:
            raise KeyError(name)
        return SimpleNamespace(pw_uid=uids[name], pw_name=name)

    def fake_peer(self, conn):
        name = conn.getsockname()
        if isinstance(name, bytes):
            name = name.decode()
        return 1001 if str(name).endswith('chat.sock') else 1002

    def start(self):
        server = executors.start_server(self.home, executors.read_config(self.home))
        self.addCleanup(lambda: executors.stop_server(self.home, server))
        return server

    def spawn_executor(self, role, socket_path):
        stop = threading.Event()
        thread = threading.Thread(target=executors.executor_loop,
                                  args=(role, socket_path, str(self.root / ('state-' + role))),
                                  kwargs={'stop': stop}, daemon=True)
        thread.start()
        self.addCleanup(stop.set)
        for _ in range(100):
            with executors._LOCKS:
                server = executors._SERVERS.get(str(self.home.resolve()))
            if server and server.channels[role].connection is not None:
                break
            time.sleep(0.01)
        else:
            self.fail('executor did not connect: ' + role)
        return thread

    def fake_native(self, role, behavior):
        test = self

        class FakeApp:
            def __init__(self, home, config, owner_tag):
                self.home, self.config, self.owner_tag = home, config, owner_tag
                self.dispatches = []
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def close(self): pass
            def turn(self, text, thread, specs, instructions, dispatch, timeout, **cb):
                cb['on_start']('thread-' + role, 'turn-1')
                behavior(self, dispatch, cb)
                return Reply('thread-' + role, 'turn-1', 'remote-' + role + '-answer')

        def factory(home, config, role_arg, owner_tag):
            self.assertEqual(role_arg, role)
            # Executor state dir must not be the trusted home or contain config/db.
            self.assertFalse(str(home).startswith(str(self.home)))
            self.assertNotIn('slack', config)
            self.assertNotIn('policy', config)
            return FakeApp(home, config, owner_tag)
        return factory

    @unittest.skipUnless(os.environ.get('VARDNOX_TEST_CODEX'), 'real Codex binary not selected')
    def test_metered_executor_real_turn(self):
        from test_dot_native import loopback
        fixture = loopback(self, self.root / 'fixture-profile')
        self.config_path.write_text(self.config_path.read_text()
            .replace('127.0.0.1:9999', f'127.0.0.1:{fixture.server_port}')
            .replace('executable = "codex"', 'executable = ' + json.dumps(os.environ['VARDNOX_TEST_CODEX'])))
        self.start()
        self.spawn_executor('chat', self.chat_sock)
        ident = store.ingest(self.home, self.state, self.owner, 'main', 'metered-exec', 'hello', thread_ts='1.1')
        with patch.dict(os.environ, {'VARDNOX_DOT_KEY': 'trusted-fixture-secret'}):
            session.process_one(self.home, self.state)
        result = self.state.db.execute('SELECT status,response FROM dot_inbox WHERE id=?',(ident,)).fetchone()
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['response'], fixture.reply)
        self.assertEqual(len(fixture.requests), 2)
        usage = Toolbox(self.home, self.state, self.owner, 'main').usage(inbox=ident)
        self.assertEqual(usage['reservations'], 1)
        self.assertEqual(usage['upstream']['requests'], 2)
        self.assertEqual(usage['upstream']['observed_input_tokens'], 14)
        self.assertEqual(usage['upstream']['observed_output_tokens'], 6)

    def test_chat_turn_and_tool_callbacks_run_in_trusted_daemon(self):
        self.start()
        self.spawn_executor('chat', self.chat_sock)
        seen = {}

        def behavior(app, dispatch, cb):
            # Tool dispatch callback executes against the daemon DB.
            status = dispatch('vardnox_status', {}, 's1')
            seen['status'] = status
            seen['control'] = cb['control']()
            with self.assertRaises(ValueError) as err:
                dispatch('vardnox_task_submit', {'owner': 'bad'}, 'bad')
            seen['error'] = getattr(err.exception, 'public_code', str(err.exception))

        with patch('vardnox.dot.native.open_server', side_effect=self.fake_native('chat', behavior)) as opener:
            ident = store.ingest(self.home, self.state, self.owner, 'main', 'ev1', 'hello', thread_ts='1.1')
            self.assertEqual(session.process_one(self.home, self.state), ident)
        row = self.state.db.execute('SELECT status,native_thread,error FROM dot_inbox WHERE id=?', (ident,)).fetchone()
        self.assertEqual((row['status'], row['native_thread'], row['error']), ('completed', 'thread-chat', None))
        self.assertEqual(seen['status']['dot_enabled'], True)
        self.assertEqual(seen['error'], 'invalid_arguments')
        self.assertEqual(self.state.db.execute('SELECT COUNT(*) FROM call_attempts').fetchone()[0], 0)
        self.assertEqual(self.state.db.execute('SELECT COUNT(*) FROM dot_attempts').fetchone()[0], 1)
        self.assertEqual(len(opener.call_args_list), 1)
        # Credential passed per job is not persisted into executor state.
        state_dir = self.root / 'state-chat'
        self.assertTrue(state_dir.is_dir())
        self.assertFalse(any(p.name == 'tasks' for p in state_dir.iterdir()))

    def test_research_turn_progress_and_lease_through_remote_executor(self):
        self.start()
        self.spawn_executor('research', self.research_sock)
        ident = store.ingest(self.home, self.state, self.owner, 'main', 'ev2', 'create work', thread_ts='1.1')
        self.state.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (ident,))
        box = Toolbox(self.home, self.state, self.owner, 'main', inbox_id=ident, branch=1)
        task = box.dispatch('vardnox_task_submit', {'task': 'remote research'}, 'c')['after']['id']
        self.state.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (ident,))

        def behavior(app, dispatch, cb):
            dispatch('vardnox_progress', {'text': 'remote progress'}, 'p1')
            status = dispatch('vardnox_status', {}, 's')
            self.assertEqual(status['task']['id'], task)

        with patch('vardnox.dot.native.open_server', side_effect=self.fake_native('research', behavior)):
            self.assertEqual(background.process_one(self.home, self.state), task)
        job = operations.task_record(self.state.db, task)
        self.assertEqual((job['status'], job['result']), ('succeeded', 'remote-research-answer'))
        run = self.state.db.execute('SELECT * FROM dot_runs WHERE task_id=?', (task,)).fetchone()
        self.assertEqual((run['status'], run['lease_gen'], run['closed'], run['progress']),
                         ('succeeded', 1, 1, 'remote progress'))
        self.assertEqual(self.state.db.execute('SELECT COUNT(*) FROM call_attempts WHERE task_id=?', (task,)).fetchone()[0], 1)

    def test_rejected_nested_script_does_not_orphan_the_research_queue(self):
        self.config_path.write_text(self.config_path.read_text().replace(
            '["tasks", "schedules"]', '["tasks", "schedules", "scripts"]'))
        self.start()
        self.spawn_executor('research', self.research_sock)
        ident = store.ingest(self.home, self.state, self.owner, 'main', 'ev-script', 'work', thread_ts='1.1')
        self.state.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (ident,))
        box = Toolbox(self.home, self.state, self.owner, 'main', inbox_id=ident, branch=1)
        task = box.dispatch('vardnox_task_submit', {'task': 'test', 'allow_scripts': True}, 'one')['after']['id']
        other = box.dispatch('vardnox_task_submit', {'task': 'next'}, 'two')['after']['id']
        self.state.db.execute("UPDATE dot_inbox SET status='completed' WHERE id=?", (ident,))

        replies = []

        def nested(app, dispatch, cb):
            saved = dispatch('vardnox_script_save', dict(name='check', description='check', code='pass'), 'save')
            replies.append(dispatch('vardnox_script_test', {'version': saved['version']}, 'test'))

        with patch('vardnox.dot.native.open_server', side_effect=self.fake_native('research', nested)):
            self.assertEqual(background.process_one(self.home, self.state), task)
        row = self.state.db.execute('SELECT receipt FROM dot_script_runs WHERE task_id=?', (task,)).fetchone()
        receipt = json.loads(row[0])
        self.assertEqual(replies, [receipt])
        self.assertEqual((receipt['status'], receipt['error'], receipt['closed']), ('failed', 'executor_busy', True))
        self.assertEqual(operations.task_record(self.state.db, task)['process_closed'], 1)
        self.assertEqual(background.process_one(self.home, self.state, executors={'harness': lambda ctx: 'ok'}), other)

        with patch.object(executors.ExecutorServer, 'drive', side_effect=NativeError('executor_busy')):
            remote = executors.run_script(self.home, {}, 1, {'version': 'v'}, b'{}', 1, lambda: None)
        self.assertFalse(remote['closed'])

    def test_fail_closed_without_connected_executor_and_wrong_uid_rejected(self):
        self.start()
        # No executor connected yet: chat turn fails rather than running locally.
        with patch('vardnox.dot.native.open_server', side_effect=AssertionError('must not run locally')):
            ident = store.ingest(self.home, self.state, self.owner, 'main', 'ev3', 'hello', thread_ts='1.1')
            session.process_one(self.home, self.state)
        row = self.state.db.execute('SELECT status,error FROM dot_inbox WHERE id=?', (ident,)).fetchone()
        self.assertEqual((row['status'], row['error']), ('failed', 'executor_unavailable'))
        # Wrong uid peer is rejected by SO_PEERCRED mapping.
        with patch('vardnox.dot.executors._peer_uid', return_value=9999):
            with self.assertRaises(ConnectionError):
                executors._Client(self.chat_sock, 'chat')
        # Wrong role on a socket is rejected as well.
        with self.assertRaises(ConnectionError):
            executors._Client(self.chat_sock, 'research')

    def test_executor_loss_mid_turn_reports_needs_review_not_success(self):
        self.start()
        stop = threading.Event()

        def killable_native(home, config, role, owner):
            class App:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def close(self): pass
                def turn(self, *a, **k):
                    time.sleep(0.3)
                    raise NativeError('process_exit')
            return App()

        with patch('vardnox.dot.native.open_server', side_effect=killable_native):
            thread = threading.Thread(target=executors.executor_loop,
                                      args=('chat', self.chat_sock, str(self.root / 'state-chat')),
                                      kwargs={'stop': stop, 'max_jobs': 1}, daemon=True)
            thread.start()
            for _ in range(100):
                server = executors._SERVERS[str(self.home.resolve())]
                if server.channels['chat'].connection is not None:
                    break
                time.sleep(0.01)
            ident = store.ingest(self.home, self.state, self.owner, 'main', 'ev4', 'hello', thread_ts='1.1')
            session.process_one(self.home, self.state)
        row = self.state.db.execute('SELECT status,error FROM dot_inbox WHERE id=?', (ident,)).fetchone()
        self.assertEqual((row['status'], row['error']), ('failed', 'process_exit'))


if __name__ == '__main__':
    unittest.main()
