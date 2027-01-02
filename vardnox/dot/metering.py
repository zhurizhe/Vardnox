"""Trusted, per-turn Responses transport meter.

Only the registered Responses POST is forwarded. The disposable loopback
credential binds all requests to one reserved local attempt; the real key
never enters the native/executor process. Record intent before transmission,
and retain only upstream receipt metadata (no prompts, headers or bodies).
"""
from contextlib import contextmanager, closing, suppress
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
from urllib.parse import urlsplit
import uuid

from ..editions.app_server import NativeError
from . import native

MAX_REQUEST = 32 * 1024 * 1024
MAX_RESPONSE = 32 * 1024 * 1024
MAX_LINE = 2 * 1024 * 1024
ID = re.compile(r'[A-Za-z0-9_.:-]{1,256}\Z')


class MeteredConfig(dict):
    """In-process credential only; never serialized into a config file."""
    def __init__(self, config, token):
        super().__init__(config)
        self.meter_credential = token
        self.meter_server = None

    def halted(self):
        return self.meter_server.halt_reason if self.meter_server is not None else None


def _tokens(value):
    return value if type(value) is int and 0 <= value <= 2**53 else None


def _receipt(payload):
    if not isinstance(payload, dict):
        return None, None, None
    response_id = payload.get('id')
    response_id = response_id if isinstance(response_id, str) and ID.fullmatch(response_id) else None
    usage = payload.get('usage')
    if not isinstance(usage, dict):
        return response_id, None, None
    return response_id, _tokens(usage.get('input_tokens')), _tokens(usage.get('output_tokens'))


class Ledger:
    def __init__(self, database, role, attempt_id, model, *, inbox_id=None, task_id=None, run_id=None):
        self.database = database
        self.role, self.attempt_id, self.model = role, attempt_id, model
        self.inbox_id, self.task_id, self.run_id = inbox_id, task_id, run_id

    def _db(self):
        return sqlite3.connect(self.database, timeout=5, isolation_level=None)

    def begin(self):
        request_id = uuid.uuid4().hex
        with closing(self._db()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if self.role == 'chat':
                bound = db.execute("SELECT 1 FROM dot_attempts WHERE id=? AND inbox_id=? AND outcome='started'",
                                   (self.attempt_id, self.inbox_id)).fetchone()
            else:
                bound = db.execute("SELECT 1 FROM call_attempts WHERE id=? AND task_id=? AND run_id IS ? AND outcome='started'",
                                   (self.attempt_id, self.task_id, self.run_id)).fetchone()
            if not bound:
                raise NativeError('stale_executor')
            db.execute("""INSERT INTO dot_upstream_requests
                (request_id,role,attempt_id,inbox_id,task_id,run_id,model,status,created)
                VALUES(?,?,?,?,?,?,?,'sending',?)""",
                (request_id,self.role,self.attempt_id,self.inbox_id,self.task_id,self.run_id,self.model,time.time()))
        return request_id

    def finish(self, request_id, status, http_status=None, payload=None):
        response_id, inp, out = _receipt(payload)
        if status == 'completed' and (response_id is None or inp is None or out is None):
            status = 'usage_unknown'
        with closing(self._db()) as db:
            # Duplicate stream terminal events and shutdown cannot charge twice.
            db.execute("""UPDATE dot_upstream_requests SET status=?,http_status=?,response_id=?,
                input_tokens=?,output_tokens=?,finished=? WHERE request_id=? AND status='sending'""",
                (status,http_status,response_id,inp,out,time.time(),request_id))

    def seal(self):
        with closing(self._db()) as db:
            db.execute("""UPDATE dot_upstream_requests SET status='unknown',finished=?
                WHERE role=? AND attempt_id=? AND status='sending'""",
                (time.time(),self.role,self.attempt_id))


def summarize(db, *, inbox_id=None, task_id=None):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dot_upstream_requests'").fetchone():
        return None
    column, ident = ('inbox_id', inbox_id) if inbox_id is not None else ('task_id', task_id)
    rows = [dict(r) for r in db.execute(f"""SELECT request_id,role,attempt_id,inbox_id,task_id,run_id,
        model,status,http_status,response_id,input_tokens,output_tokens,created,finished
        FROM dot_upstream_requests WHERE {column}=? ORDER BY id""", (ident,))]
    if not rows:
        return None
    # A hard process exit can leave a durable sending intent. When the
    # local attempt was reconciled by recovery, show that request as unknown.
    role = 'chat' if inbox_id is not None else 'research'
    attempts = {r[0]: r[1] for r in db.execute(
        "SELECT id,outcome FROM dot_attempts WHERE inbox_id=?" if role == 'chat'
        else "SELECT id,outcome FROM call_attempts WHERE task_id=?", (ident,))}
    for row in rows:
        if row['status'] == 'sending' and attempts.get(row['attempt_id']) != 'started':
            row['status'] = 'unknown'
    known = [r for r in rows if r['input_tokens'] is not None and r['output_tokens'] is not None]
    # Totals are observed, not evidence of actual vendor billing. Never turn
    # missing usage into zero or silently conflate local and provider attempts.
    return {'source': 'dot_upstream_requests', 'requests': len(rows),
            'usage_known_requests': len(known), 'usage_unknown_requests': len(rows)-len(known),
            'local_attempts_without_receipts': len(set(attempts) - {r['attempt_id'] for r in rows}),
            'observed_input_tokens': sum(r['input_tokens'] for r in known) if known else None,
            'observed_output_tokens': sum(r['output_tokens'] for r in known) if known else None,
            'rows': rows}


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    def handle_error(self, request, client_address):
        # Never log provider error payloads, headers or user inputs.
        pass


class _Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'

    def log_message(self, *args):
        pass

    def do_POST(self):
        srv = self.server
        self.close_connection = True
        self.connection.settimeout(min(15, srv.timeout))
        # Never allow an arbitrary URL, method or credential to reach upstream.
        if self.path != '/v1/responses' or not hmac.compare_digest(
                self.headers.get('Authorization', ''), 'Bearer ' + srv.token):
            self.send_error(403)
            return
        try:
            length = int(self.headers.get('Content-Length', ''))
            if not 0 < length <= MAX_REQUEST or self.headers.get('Transfer-Encoding'):
                raise ValueError
            body = self.rfile.read(length)
            payload = json.loads(body)
            if len(body) != length or not isinstance(payload, dict) or payload.get('model') != srv.route['model']:
                raise ValueError
        except (ValueError, OSError, RecursionError):
            self.send_error(400)
            return
        if not srv.key or '\n' in srv.key or '\r' in srv.key:
            self.send_error(401)
            return
        # Start only while this turn is active; a closed turn cannot add rows.
        with srv.lock:
            if srv.closed:
                self.send_error(410)
                return
            if srv.halt_reason:
                self.send_error(429)
                return
            if srv.guard is not None:
                try:
                    srv.guard()
                except (ValueError, NativeError, OSError):
                    srv.halt_reason = 'policy_drift'
                    self.send_error(403)
                    return
            if srv.max_tokens is not None:
                if srv.active:
                    self.send_error(409)
                    return
                # Reserve conservatively based on serialized input bytes plus
                # framing allowance, before issuing the provider request. The
                # observed receipt is still the authoritative usage evidence.
                input_bound = len(body) + 2048
                remaining = srv.max_tokens - srv.tokens - input_bound
                if remaining <= 0:
                    srv.halt_reason = 'token_limit'
                    self.send_error(429)
                    return
                requested = payload.get('max_output_tokens', 32768)
                if type(requested) is not int or requested <= 0:
                    self.send_error(400)
                    return
                payload['max_output_tokens'] = min(requested, remaining)
                body = json.dumps(payload, ensure_ascii=False, allow_nan=False,
                                  separators=(',', ':')).encode('utf-8')
            if srv.max_requests is not None and srv.requests >= srv.max_requests:
                self.send_error(429)
                return
            srv.requests += 1
            try:
                request_id = srv.ledger.begin()
            except (sqlite3.Error, NativeError):
                self.send_error(503)
                return
            parsed = urlsplit(srv.route['base_url'])
            cls = http.client.HTTPSConnection if parsed.scheme == 'https' else http.client.HTTPConnection
            conn = cls(parsed.hostname, parsed.port, timeout=srv.timeout)
            srv.active.add(conn)
        status = None
        finished = False
        sent_headers = False

        def finish(kind, result=None):
            nonlocal finished
            if srv.max_tokens is not None:
                response_id, inp, out = _receipt(result)
                with srv.lock:
                    if inp is not None and out is not None:
                        srv.tokens += inp + out
                    if status == 429:
                        srv.halt_reason = 'rate_limit'
                    elif kind != 'completed' or response_id is None or inp is None or out is None:
                        srv.halt_reason = 'usage_unknown'
                    elif not isinstance(result, dict) or result.get('model') != srv.route['model']:
                        srv.halt_reason = 'response_mismatch'
                        kind = 'unknown'
                    elif srv.tokens > srv.max_tokens:
                        srv.halt_reason = 'token_limit'
            srv.ledger.finish(request_id, kind, status, result)
            finished = True

        try:
            path = parsed.path.rstrip('/') + '/responses'
            headers = {'Authorization': 'Bearer ' + srv.key, 'Content-Type': 'application/json',
                       'Accept': self.headers.get('Accept', 'text/event-stream'),
                       'Accept-Encoding': 'identity', 'Connection': 'close'}
            # No redirects, no alternate provider, no automatic retry.
            conn.request('POST', path, body=body, headers=headers)
            response = conn.getresponse()
            status = response.status
            raw_type = response.getheader('Content-Type', 'application/json')
            streaming = 200 <= status < 300 and 'text/event-stream' in raw_type.lower()
            ctype = 'text/event-stream' if streaming else 'application/json'
            if not streaming:
                raw = response.read(MAX_RESPONSE+1)
                if len(raw) > MAX_RESPONSE:
                    raise ValueError
                if 200 <= status < 300:
                    try:
                        result = json.loads(raw)
                    except (ValueError, RecursionError):
                        result = {}
                    finish('completed' if isinstance(result, dict) and result.get('status') == 'completed' else 'unknown', result)
                else:
                    finish('http_error')
                if srv.max_tokens is not None and srv.halt_reason and 200 <= status < 300:
                    self.send_error(502)
                    return
                self.send_response(status)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(raw)))
                retry = response.getheader('Retry-After')
                if retry and len(retry) <= 128 and '\r' not in retry and '\n' not in retry:
                    self.send_header('Retry-After', retry)
                self.end_headers()
                sent_headers = True
                self.wfile.write(raw)
                return
            self.send_response(status)
            self.send_header('Content-Type', ctype)
            self.end_headers()
            sent_headers = True
            total = 0
            data = []
            event_bytes = 0
            deadline = time.monotonic() + srv.timeout
            while True:
                if time.monotonic() > deadline:
                    raise TimeoutError
                line = response.readline(MAX_LINE+1)
                if not line:
                    break
                total += len(line)
                event_bytes += len(line)
                if len(line) > MAX_LINE or total > MAX_RESPONSE or event_bytes > MAX_LINE:
                    raise ValueError
                if line.startswith(b'data:'):
                    data.append(line[5:].strip())
                if line in (b'\n', b'\r\n'):
                    if data and not finished:
                        try:
                            event = json.loads(b'\n'.join(data))
                        except (ValueError, RecursionError):
                            event = {}
                        if isinstance(event, dict):
                            typ = event.get('type')
                            if typ in ('response.completed', 'response.failed', 'response.incomplete'):
                                result = event.get('response')
                                kind = 'completed' if typ == 'response.completed' else 'incomplete'
                                # Commit before relaying terminal evidence; Codex may
                                # close immediately, or the worker may be interrupted.
                                finish(kind, result)
                                if srv.max_tokens is not None and srv.halt_reason:
                                    return
                    data = []
                    event_bytes = 0
                self.wfile.write(line)
                self.wfile.flush()
            if not finished:
                finish('unknown')
        except (OSError, http.client.HTTPException, ValueError, sqlite3.Error):
            if not finished:
                with suppress(sqlite3.Error):
                    finish('unknown')
            if not sent_headers:
                with suppress(OSError):
                    self.send_error(502)
        finally:
            conn.close()
            with srv.lock:
                srv.active.discard(conn)


@contextmanager
def transport(state, config, role, attempt_id, timeout, *, inbox_id=None, task_id=None, run_id=None,
              max_requests=None, max_tokens=None, guard=None):
    """Per-attempt authenticated loopback; credentials stay in trusted process."""
    routing = native.route(config)
    ledger = Ledger(state.database, role, attempt_id, routing['model'],
                    inbox_id=inbox_id, task_id=task_id, run_id=run_id)
    srv = _Server(('127.0.0.1', 0), _Handler)
    srv.route, srv.ledger, srv.key = routing, ledger, os.environ.get('VARDNOX_DOT_KEY')
    srv.token, srv.timeout = secrets.token_urlsafe(32), max(1, float(timeout))
    srv.lock, srv.active, srv.closed = threading.Lock(), set(), False
    srv.max_requests, srv.requests = max_requests, 0
    srv.max_tokens, srv.tokens, srv.guard, srv.halt_reason = max_tokens, 0, guard, None
    thread = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': .05}, daemon=True)
    thread.start()
    local_config = MeteredConfig(config, srv.token)
    local_config.meter_server = srv
    local_config['dot'] = {**config['dot'], 'base_url': f'http://127.0.0.1:{srv.server_port}/v1',
                           'billing': 'local'}
    try:
        yield local_config
    finally:
        with srv.lock:
            srv.closed = True
            for conn in list(srv.active):
                if conn.sock:
                    with suppress(OSError):
                        conn.sock.shutdown(socket.SHUT_RDWR)
                conn.close()
            ledger.seal()
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)
