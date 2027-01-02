"""Test actual HTTP request boundaries and privacy, independent of Codex."""
from contextlib import closing
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from vardnox.core.governance import read_config
from vardnox.core.state import State
from vardnox.dot import budget, metering, store
from vardnox.dot.tools import Toolbox
from vardnox.home import initialize
from test_dot_session import DOT


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers['Content-Length']))
        srv = self.server
        srv.calls.append((self.path, self.headers.get('Authorization')))
        status, response = srv.reply
        self.send_response(status)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        if response:
            self.wfile.write(response)

def event(response_id, usage, model=None):
    e = {'type': 'response.completed', 'response': {'id': response_id,
         'status': 'completed', 'usage': usage}}
    if model is not None:
        e['response']['model'] = model
    return b'event: response.completed\ndata: ' + json.dumps(e).encode() + b'\n\n'


class MeteringTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        initialize(self.home)
        self.api = self.enterContext(ThreadingHTTPServer(('127.0.0.1', 0), Provider))
        self.api.calls = []
        self.api.reply = 200, event('r1', {'input_tokens': 7, 'output_tokens': 3})
        thread = threading.Thread(target=self.api.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.api.shutdown)
        (self.home / 'config.toml').write_text(DOT.replace('127.0.0.1:9999', f'127.0.0.1:{self.api.server_port}'))
        self.state = State(self.home)
        self.addCleanup(self.state.db.close)
        self.config = read_config(self.home)
        self.owner = store.owner_key(('A1', 'T1', 'U1', 'B1'), 'D1')
        self.inbox = store.ingest(self.home, self.state, self.owner, 'main', 'e1', 'secret prompt', thread_ts='1.1')
        self.state.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (self.inbox,))
        self.attempt = budget.reserve(self.state, self.config, inbox_id=self.inbox)
        self.enterContext(patch.dict(os.environ, {'VARDNOX_DOT_KEY': 'provider-secret'}))

    def request(self, config, *, token=None, path='/v1/responses', model='gpt-5'):
        parsed = urlsplit(config['dot']['base_url'])
        with closing(http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=4)) as conn:
            conn.request('POST', path, body=json.dumps({'model': model, 'input': 'secret body'}),
                         headers={'Authorization': 'Bearer ' + (config.meter_credential if token is None else token)})
            response = conn.getresponse()
            return response.status, response.read()

    def meter(self):
        return metering.transport(self.state, self.config, 'chat', self.attempt, 4, inbox_id=self.inbox)

    def usage(self):
        return Toolbox(self.home, self.state, self.owner, 'main').usage(inbox=self.inbox)

    def test_two_real_requests_one_local_attempt_and_no_secrets(self):
        with self.meter() as config:
            self.assertNotEqual(config.meter_credential, 'provider-secret')
            self.assertEqual(self.request(config, token='bad')[0], 403)
            self.assertEqual(self.request(config, path='/other')[0], 403)
            self.assertEqual(self.request(config, model='other')[0], 400)
            # Repeated terminal event is one receipt for one request.
            self.api.reply = (200, self.api.reply[1] * 2)
            self.assertEqual(self.request(config)[0], 200)
            self.api.reply = (200, event('r2', {'input_tokens': 5, 'output_tokens': 2}))
            self.assertEqual(self.request(config)[0], 200)
        usage = self.usage()
        self.assertEqual(usage['reservations'], 1)
        self.assertEqual(usage['upstream']['requests'], 2)
        self.assertEqual(usage['upstream']['observed_input_tokens'], 12)
        self.assertEqual(usage['upstream']['observed_output_tokens'], 5)
        self.assertEqual(usage['upstream']['usage_unknown_requests'], 0)
        self.assertEqual(self.api.calls, [('/v1/responses', 'Bearer provider-secret')]*2)
        data = json.dumps(usage)
        for secret in ('provider-secret', 'secret body', 'secret prompt'):
            self.assertNotIn(secret, data)
        self.assertEqual(usage['provider_balance'], 'UNKNOWN')
        with self.assertRaisesRegex(ValueError, 'object_not_visible'):
            Toolbox(self.home, self.state, store.owner_key(('A1','T1','U2','B1'),'D2'), 'main').usage(inbox=self.inbox)

    def test_failed_missing_usage_and_partial_stream_are_not_zero(self):
        with self.meter() as config:
            self.api.reply = 429, b''
            self.assertEqual(self.request(config)[0], 429)
            self.api.reply = 200, event('r2', {'input_tokens': True, 'output_tokens': -1})
            self.assertEqual(self.request(config)[0], 200)
            self.api.reply = 200, b'data: {"type":"response.created"}\n\n'
            self.assertEqual(self.request(config)[0], 200)
        usage = self.usage()['upstream']
        self.assertEqual(usage['requests'], 3)
        self.assertEqual(usage['usage_unknown_requests'], 3)
        self.assertIsNone(usage['observed_input_tokens'])
        self.assertIsNone(usage['observed_output_tokens'])
        self.assertEqual([r['status'] for r in usage['rows']], ['http_error','usage_unknown','unknown'])
        self.assertEqual(usage['rows'][0]['http_status'], 429)

    def test_strict_transport_revocation_and_unknown_use_stop_before_next_request(self):
        allowed = [True]
        def guard():
            if not allowed[0]:
                raise ValueError('policy_drift')
        with metering.transport(self.state, self.config, 'chat', self.attempt, 4,
                                inbox_id=self.inbox, max_requests=5, max_tokens=100000,
                                guard=guard) as config:
            self.api.reply = 200, event('r1', {'input_tokens': 7, 'output_tokens': 3}, model='gpt-5')
            self.assertEqual(self.request(config)[0], 200)
            allowed[0] = False
            self.assertEqual(self.request(config)[0], 403)
            self.assertEqual(len(self.api.calls), 1)
        with metering.transport(self.state, self.config, 'chat', self.attempt, 4,
                                inbox_id=self.inbox, max_requests=5, max_tokens=100000) as config:
            self.api.reply = 200, event('r2', {}, model='gpt-5')
            self.assertEqual(self.request(config)[0], 200)
            self.assertEqual(self.request(config)[0], 429)
            self.assertEqual(len(self.api.calls), 2)
        self.assertEqual(self.usage()['upstream']['usage_unknown_requests'], 1)

    def test_strict_transport_model_drift_budget_and_429_no_more_requests(self):
        with metering.transport(self.state, self.config, 'chat', self.attempt, 4,
                                inbox_id=self.inbox, max_requests=5, max_tokens=1) as config:
            self.assertEqual(self.request(config)[0], 429)
            self.assertEqual(len(self.api.calls), 0)
        with metering.transport(self.state, self.config, 'chat', self.attempt, 4,
                                inbox_id=self.inbox, max_requests=5, max_tokens=100000) as config:
            self.api.reply = 200, event('r3', {'input_tokens': 7, 'output_tokens': 3}, model='other')
            self.request(config)
            self.assertEqual(self.request(config)[0], 429)
            self.assertEqual(len(self.api.calls), 1)
        with metering.transport(self.state, self.config, 'chat', self.attempt, 4,
                                inbox_id=self.inbox, max_requests=5, max_tokens=100000) as config:
            self.api.reply = 429, b''
            self.assertEqual(self.request(config)[0], 429)
            self.assertEqual(self.request(config)[0], 429)
            self.assertEqual(len(self.api.calls), 2)

    def test_durable_intent_and_seal_only_one_attempt(self):
        ledger = metering.Ledger(self.state.database,'chat',self.attempt,'gpt-5',inbox_id=self.inbox)
        rid = ledger.begin()
        self.assertEqual(self.usage()['upstream']['rows'][0]['status'], 'sending')
        ledger.seal()
        ledger.finish(rid, 'completed', 200, {'id':'late', 'usage':{'input_tokens':1,'output_tokens':1}})
        self.assertEqual(self.usage()['upstream']['rows'][0]['status'], 'unknown')
        self.assertIsNone(self.usage()['upstream']['observed_input_tokens'])

    def test_hard_exit_sending_intent_reports_unknown_after_recovery(self):
        ledger = metering.Ledger(self.state.database,'chat',self.attempt,'gpt-5',inbox_id=self.inbox)
        ledger.begin()
        self.state.db.execute("UPDATE dot_attempts SET outcome='needs_review' WHERE id=?", (self.attempt,))
        self.assertEqual(self.usage()['upstream']['rows'][0]['status'], 'unknown')
        self.assertIsNone(self.usage()['upstream']['observed_input_tokens'])
        # Historical evidence remains durable, not fabricated into a receipt.
        self.assertEqual(self.state.db.execute("SELECT status FROM dot_upstream_requests").fetchone()[0], 'sending')

    def test_migrate_existing_v9_without_charging(self):
        self.state.db.execute('DROP TABLE dot_upstream_requests')
        self.state.db.execute('PRAGMA user_version=9')
        with closing(State(self.home).db) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 11)
            self.assertEqual(db.execute('SELECT count(*) FROM dot_attempts').fetchone()[0], 1)
            self.assertIsNone(metering.summarize(db, inbox_id=self.inbox))
