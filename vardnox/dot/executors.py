"""OS-level role execution isolation: trusted management daemon + restricted executors.

When ``[dot.executors]`` is enabled, the trusted worker process owns the
database, configuration and credentials and listens on two Unix sockets. The
chat and research executors run as separate OS users (``chat_user`` /
``research_user``) with their own private state directories and no database,
config or secret access. They connect to their role socket, long-poll for one
turn/script job, run Codex/scripts locally under their own uid and bwrap view,
and forward tool/control callbacks over the socket. All authoritative reads and
writes execute in the trusted daemon on the orchestration thread.
"""

import base64
from concurrent.futures import Future
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import select
import socket
import struct
import threading
import time
from types import SimpleNamespace

from ..core.governance import read_config
from ..editions.app_server import NativeError

SAFE_CODE = re.compile(r"[a-z][a-z0-9_]{1,63}\Z")
MAX_LINE = 20 * 1024 * 1024
ROLES = ('chat', 'research')
_SETTINGS_KEYS = {'enabled', 'chat_socket', 'research_socket', 'chat_user', 'research_user'}
_LOCKS = threading.RLock()
_SERVERS = {}
_LOOPBACK_LIMIT = 1.5


def settings(config):
    """Validated executor settings; None when disabled, ValueError when invalid."""
    spec = config.get('dot', {}).get('executors')
    if spec is None:
        return None
    if not isinstance(spec, dict) or spec.keys() - _SETTINGS_KEYS:
        raise ValueError('invalid_executor_config')
    enabled_flag = spec.get('enabled', False)
    if type(enabled_flag) is not bool:
        raise ValueError('invalid_executor_config')
    if not enabled_flag:
        return None
    result = {}
    for role in ROLES:
        path = spec.get(role + '_socket')
        user = spec.get(role + '_user')
        if not isinstance(path, str) or not os.path.isabs(path) or '\n' in path:
            raise ValueError('invalid_executor_socket')
        if not isinstance(user, str) or not user:
            raise ValueError('invalid_executor_user')
        try:
            entry = pwd.getpwnam(user)
        except KeyError:
            raise ValueError('invalid_executor_user') from None
        result[role] = {'socket': path, 'user': user, 'uid': entry.pw_uid}
    if result['chat']['socket'] == result['research']['socket']:
        raise ValueError('invalid_executor_socket')
    if result['chat']['uid'] == result['research']['uid']:
        raise ValueError('executor_roles_require_distinct_users')
    return result


def enabled(config):
    return settings(config) is not None


class _PendingJob:
    def __init__(self, payload):
        self.payload = payload
        self.cond = threading.Condition()
        self.incoming = None
        self.done = False
        self.result = None
        self.error = None
        self.aborted = None
        self.job_id = 0


def _peer_uid(conn):
    if hasattr(socket, 'SO_PEERCRED') and hasattr(socket, 'SOL_SOCKET'):
        data = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
        # Linux struct ucred is (pid, uid, gid) in native byte order.
        _, uid, _ = struct.unpack('3i', data)
        return uid
    if hasattr(conn, 'getpeereid'):
        uid, _ = conn.getpeereid()
        return uid
    raise OSError('peer credentials unavailable')


class _BufferedSocket:
    """Newline JSON framing with a small read buffer."""

    def __init__(self, sock):
        self.sock = sock
        self.buffer = bytearray()

    def send(self, message):
        data = json.dumps(message, ensure_ascii=False, allow_nan=False).encode() + b'\n'
        if len(data) > MAX_LINE:
            raise ConnectionError('too_large')
        self.sock.sendall(data)

    def recv(self):
        while True:
            index = self.buffer.find(b'\n')
            if index >= 0:
                line = bytes(self.buffer[:index])
                del self.buffer[:index + 1]
                if len(line) > MAX_LINE:
                    raise ConnectionError('too_large')
                try:
                    message = json.loads(line.decode())
                except (ValueError, UnicodeError):
                    raise ConnectionError('invalid_message') from None
                if not isinstance(message, dict):
                    raise ConnectionError('invalid_message')
                return message
            if len(self.buffer) > MAX_LINE:
                raise ConnectionError('too_large')
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError('closed')
            self.buffer.extend(chunk)

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class _Channel:
    def __init__(self, role, uid):
        self.role = role
        self.uid = uid
        self.cond = threading.Condition()
        self.connection = None
        self.pending = None
        self.stop = False


def _error_code(exc):
    if isinstance(exc, NativeError):
        code = exc.code
    elif isinstance(exc, ValueError):
        code = getattr(exc, 'public_code', None) or str(exc)
    else:
        code = 'invalid_arguments'
    return code if isinstance(code, str) and SAFE_CODE.fullmatch(code) else 'invalid_arguments'


class _NotDispatched(NativeError):
    """Only raised locally, before an executor can have received the work."""


class ExecutorServer:
    def __init__(self, home, config):
        self.home = Path(home).resolve()
        self.config = config
        self.settings = settings(config)
        if self.settings is None:
            raise ValueError('executor_config_disabled')
        self.channels = {role: _Channel(role, self.settings[role]['uid']) for role in ROLES}
        self.sockets = {}
        self.threads = []
        self.lock = threading.Lock()
        self.stopped = False
        self.serial = 0

    def start(self):
        for role in ROLES:
            path = self.settings[role]['socket']
            parent = Path(path).parent
            parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            try:
                os.chmod(parent, 0o755)
            except OSError:
                pass
            if os.path.lexists(path):
                try:
                    os.unlink(path)
                except OSError:
                    raise RuntimeError('executor socket path is not removable') from None
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(path)
            os.chmod(path, 0o666)
            sock.listen(4)
            self.sockets[role] = sock
            thread = threading.Thread(target=self._accept, args=(role, sock), daemon=True,
                                      name='vardnox-executor-' + role)
            self.threads.append(thread)
            thread.start()
        return self

    def stop(self):
        self.stopped = True
        for role, channel in self.channels.items():
            with channel.cond:
                channel.stop = True
                channel.cond.notify_all()
                conn = channel.connection
            if conn is not None:
                conn.close()
            sock = self.sockets.get(role)
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
                try:
                    os.unlink(self.settings[role]['socket'])
                except OSError:
                    pass

    def _accept(self, role, listener):
        while not self.stopped:
            try:
                conn, _ = listener.accept()
            except OSError:
                if self.stopped:
                    return
                continue
            threading.Thread(target=self._serve, args=(role, conn), daemon=True,
                             name='vardnox-executor-conn-' + role).start()

    def _serve(self, role, raw):
        channel = self.channels[role]
        wire = _BufferedSocket(raw)
        try:
            try:
                uid = _peer_uid(raw)
            except OSError:
                wire.send({'type': 'ready', 'ok': False, 'error': 'peer_unverified'})
                return
            hello = wire.recv()
            if (uid != channel.uid or hello.get('type') != 'hello'
                    or hello.get('role') != role):
                wire.send({'type': 'ready', 'ok': False, 'error': 'forbidden'})
                return
            with channel.cond:
                if channel.connection is not None or channel.stop:
                    wire.send({'type': 'ready', 'ok': False, 'error': 'role_in_use'})
                    return
                channel.connection = wire
            wire.send({'type': 'ready', 'ok': True})
            job = None
            while not self.stopped:
                try:
                    message = wire.recv()
                except ConnectionError:
                    break
                kind = message.get('type')
                if kind == 'pull':
                    gone = False
                    with channel.cond:
                        while channel.pending is None and not channel.stop:
                            channel.cond.wait(0.05)
                            try:
                                readable, _, _ = select.select([raw], [], [], 0)
                                if readable and not raw.recv(1, socket.MSG_PEEK):
                                    gone = True
                                    break
                            except OSError:
                                gone = True
                                break
                        if channel.stop or gone:
                            break
                        job = channel.pending
                        self.serial += 1
                        job.job_id = self.serial
                    payload = dict(job.payload)
                    payload.update(type='job', job_id=job.job_id)
                    wire.send(payload)
                elif kind == 'rpc':
                    if job is None:
                        wire.send({'type': 'rpc_result', 'id': message.get('id'), 'ok': False,
                                   'error': 'no_job'})
                        continue
                    request = {'method': message.get('method'), 'args': message.get('args') or [],
                               'event': threading.Event(), 'result': None, 'error': None}
                    with job.cond:
                        job.incoming = request
                        job.cond.notify_all()
                    if not request['event'].wait(30):
                        wire.send({'type': 'rpc_result', 'id': message.get('id'), 'ok': False,
                                   'error': 'callback_timeout'})
                        continue
                    if request['error'] is not None:
                        wire.send({'type': 'rpc_result', 'id': message.get('id'), 'ok': False,
                                   'error': request['error']})
                    else:
                        wire.send({'type': 'rpc_result', 'id': message.get('id'), 'ok': True,
                                   'result': request['result']})
                elif kind == 'done':
                    if job is None:
                        wire.send({'type': 'done_ack', 'ok': False})
                        continue
                    with job.cond:
                        if message.get('ok') is True and isinstance(message.get('result'), dict):
                            job.result = message['result']
                            job.error = None
                        else:
                            code = message.get('error')
                            job.error = NativeError(code if isinstance(code, str) and SAFE_CODE.fullmatch(code)
                                                    else 'invalid_reply')
                        job.done = True
                        job.cond.notify_all()
                    with channel.cond:
                        if channel.pending is job:
                            channel.pending = None
                        channel.cond.notify_all()
                    job = None
                    wire.send({'type': 'done_ack', 'ok': True})
                else:
                    break
        except (ConnectionError, OSError):
            pass
        finally:
            with channel.cond:
                owned = channel.connection is wire
                if owned:
                    channel.connection = None
                job = channel.pending if owned else None
                channel.cond.notify_all()
            if job is not None:
                with job.cond:
                    if not job.done:
                        job.error = NativeError('needs_review')
                        job.done = True
                    job.cond.notify_all()
            wire.close()

    def drive(self, role, payload, timeout, callbacks):
        channel = self.channels[role]
        job = _PendingJob(payload)
        with channel.cond:
            if self.stopped:
                raise _NotDispatched('isolation_unavailable')
            if channel.connection is None:
                raise _NotDispatched('executor_unavailable')
            if channel.pending is not None:
                raise _NotDispatched('executor_busy')
            channel.pending = job
            channel.cond.notify_all()
        deadline = time.monotonic() + timeout + 30
        outcome = None
        failure = None
        try:
            while True:
                with job.cond:
                    while (not job.done and job.incoming is None and job.aborted is None):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            job.aborted = NativeError('timeout')
                            break
                        job.cond.wait(min(remaining, 0.2))
                    if job.aborted is not None:
                        failure = job.aborted
                        break
                    if job.done:
                        outcome = job.result
                        failure = job.error
                        break
                    request = job.incoming
                    job.incoming = None
                request['result'], request['error'] = self._invoke(callbacks, request['method'], request['args'])
                request['event'].set()
        finally:
            with channel.cond:
                if channel.pending is job:
                    channel.pending = None
                channel.cond.notify_all()
        if failure is not None:
            raise failure
        return outcome

    def _invoke(self, callbacks, method, args):
        try:
            if method not in ('tool', 'control', 'started', 'check'):
                raise ValueError('invalid_method')
            if not isinstance(args, list):
                raise ValueError('invalid_arguments')
            if method == 'tool':
                if (len(args) != 3 or not isinstance(args[0], str)
                        or not isinstance(args[1], dict) or not isinstance(args[2], str)):
                    raise ValueError('invalid_arguments')
                return callbacks['dispatch'](args[0], args[1], args[2]), None
            if method == 'started':
                if len(args) != 2 or not all(isinstance(item, str) for item in args):
                    raise ValueError('invalid_arguments')
                callbacks['on_start'](*args)
                return None, None
            if method == 'control':
                if args:
                    raise ValueError('invalid_arguments')
                action = callbacks['control']()
                if action == 'interrupt':
                    return {'action': 'interrupt'}, None
                if isinstance(action, tuple) and len(action) == 2 and action[0] == 'steer' and isinstance(action[1], str):
                    return {'action': 'steer', 'text': action[1]}, None
                if action is None:
                    return {'action': None}, None
                return {'action': None}, None
            callbacks['check']()
            return None, None
        except Exception as exc:
            return None, _error_code(exc)

    def submit_script(self, payload, check, timeout):
        def callbacks_holder():
            return {'check': check}
        # drive() expects callbacks mapping; pass a lightweight wrapper job.
        return self._drive_script(payload, {'check': check}, timeout)

    def _drive_script(self, payload, callbacks, timeout):
        return self.drive('research', payload, timeout, callbacks)


def _server(home):
    with _LOCKS:
        server = _SERVERS.get(str(Path(home).resolve()))
        if server is None:
            raise _NotDispatched('isolation_unavailable')
        return server


def start_server(home, config):
    server = ExecutorServer(home, config).start()
    with _LOCKS:
        _SERVERS[str(Path(home).resolve())] = server
    return server


def stop_server(home, server=None):
    with _LOCKS:
        key = str(Path(home).resolve())
        current = _SERVERS.pop(key, None)
    target = server or current
    if target is not None:
        target.stop()


def _executor_config(config):
    spec = config.get('dot', {})
    return {
        'dot': {key: spec.get(key) for key in ('enabled', 'model', 'base_url', 'billing') if key in spec},
        'harness': config.get('harness', {}),
    }


def run_turn(home, role, config, owner, text, thread, specs, instructions, timeout, dispatch, control, on_start):
    server = _server(home)
    payload = {
        'kind': 'turn', 'role': role, 'config': _executor_config(config),
        'credential': getattr(config, 'meter_credential', None) or os.environ.get('VARDNOX_DOT_KEY'),
        'owner': owner, 'text': text, 'thread': thread, 'specs': specs,
        'instructions': instructions, 'timeout': timeout,
    }
    callbacks = {'dispatch': dispatch, 'control': control, 'on_start': on_start}
    try:
        result = server.drive(role, payload, timeout, callbacks)
    except TimeoutError:
        raise NativeError('timeout') from None
    if (not isinstance(result, dict) or not isinstance(result.get('thread'), str)
            or not isinstance(result.get('turn'), str) or not isinstance(result.get('text'), str)):
        raise NativeError('invalid_reply')
    return SimpleNamespace(thread=result['thread'], turn=result['turn'], text=result['text'])


def _write_artifacts(home, run_id, receipt, contents):
    if not isinstance(contents, dict):
        return
    root = Path(home).resolve() / 'dot-scripts' / 'runs' / str(run_id) / 'output'
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name, encoded in contents.items():
        if (not isinstance(name, str) or not name or name.startswith('/')
                or '..' in Path(name).parts or '\\' in name):
            continue
        expected = receipt.get('artifacts', {}).get(name)
        if not isinstance(expected, dict):
            continue
        try:
            block = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError):
            continue
        if hashlib.sha256(block).hexdigest() != expected.get('sha256'):
            continue
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        target.write_bytes(block)
        os.chmod(target, 0o600)


def run_script(home, config, run_id, row, data, timeout, check):
    payload = {
        'kind': 'script', 'role': 'research', 'run_id': run_id,
        'row': {key: row[key] for key in ('version', 'code', 'name', 'description') if key in row},
        'data': base64.b64encode(data).decode(),
        'timeout': timeout,
    }
    started = time.monotonic()
    try:
        server = _server(home)
        result = server.drive('research', payload, timeout, {'check': check})
    except NativeError as exc:
        # A remote error string cannot prove that the script never started.
        return {'run_id': run_id, 'version': row.get('version'), 'input_digest': hashlib.sha256(data).hexdigest(),
                'status': 'failed', 'error': exc.code, 'closed': isinstance(exc, _NotDispatched), 'returncode': None,
                'stdout': '', 'stderr': '', 'artifacts': {}, 'observed_at': time.time()}
    receipt = result.get('receipt') if isinstance(result, dict) else None
    if not isinstance(receipt, dict):
        raise NativeError('invalid_reply')
    _write_artifacts(home, run_id, receipt, result.get('contents'))
    return receipt


# --------------------------------------------------------------------- client

class RpcError(Exception):
    def __init__(self, code):
        self.code = code if isinstance(code, str) and SAFE_CODE.fullmatch(code) else 'invalid_arguments'
        super().__init__(self.code)


class ToolError(ValueError):
    def __init__(self, code):
        self.public_code = code if isinstance(code, str) and SAFE_CODE.fullmatch(code) else 'invalid_arguments'
        super().__init__(self.public_code)


class _Client:
    def __init__(self, socket_path, role):
        self.role = role
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(10)
        sock.connect(str(socket_path))
        self.wire = _BufferedSocket(sock)
        self.wire.send({'type': 'hello', 'role': role})
        ready = self.wire.recv()
        sock.settimeout(None)
        if ready.get('type') != 'ready' or ready.get('ok') is not True:
            self.wire.close()
            raise ConnectionError('executor rejected: ' + str(ready.get('error') or 'unknown'))
        self.serial = 0

    def pull(self):
        self.wire.send({'type': 'pull'})
        message = self.wire.recv()
        if message.get('type') != 'job':
            raise ConnectionError('unexpected pull response')
        return message

    def rpc(self, method, *args):
        self.serial += 1
        ident = self.serial
        self.wire.send({'type': 'rpc', 'id': ident, 'method': method, 'args': list(args)})
        while True:
            message = self.wire.recv()
            if message.get('type') == 'rpc_result' and message.get('id') == ident:
                if message.get('ok') is True:
                    return message.get('result')
                raise RpcError(message.get('error'))
            if message.get('type') in ('pong',):
                continue
            raise ConnectionError('unexpected rpc response')

    def done(self, ok, result=None, error=None):
        message = {'type': 'done', 'ok': bool(ok)}
        if ok:
            message['result'] = result
        else:
            message['error'] = error if isinstance(error, str) and SAFE_CODE.fullmatch(error) else 'invalid_reply'
        self.wire.send(message)
        ack = self.wire.recv()
        if ack.get('type') != 'done_ack':
            raise ConnectionError('missing done ack')

    def close(self):
        self.wire.close()


def _run_turn_job(client, state, role, job):
    credential = job.get('credential')
    previous = os.environ.get('VARDNOX_DOT_KEY')
    if isinstance(credential, str) and credential:
        os.environ['VARDNOX_DOT_KEY'] = credential
    try:
        from . import native
        config = job.get('config') or {}
        if not isinstance(config, dict):
            raise NativeError('invalid_config')

        def dispatch(name, args, call_id):
            try:
                return client.rpc('tool', name, args, call_id)
            except RpcError as exc:
                raise ToolError(exc.code) from None

        def control():
            try:
                answer = client.rpc('control') or {}
            except RpcError as exc:
                return 'interrupt' if exc.code in ('stale_executor', 'lease_expired', 'needs_review', 'cancelled') else None
            action = answer.get('action') if isinstance(answer, dict) else None
            if action == 'interrupt':
                return 'interrupt'
            if action == 'steer' and isinstance(answer.get('text'), str):
                return ('steer', answer['text'])
            return None

        def started(thread, turn):
            try:
                client.rpc('started', thread, turn)
            except RpcError:
                pass

        app = native.open_server(state, config, role, job.get('owner') or '')
        try:
            reply = app.turn(job.get('text') or '', job.get('thread'), job.get('specs') or [],
                             job.get('instructions') or '', dispatch, job.get('timeout') or 30,
                             on_start=started, control=control)
        finally:
            app.close()
        return {'ok': True, 'result': {'thread': reply.thread, 'turn': reply.turn, 'text': reply.text}}
    except NativeError as exc:
        return {'ok': False, 'error': exc.code}
    except (ValueError, OSError, ConnectionError) as exc:
        return {'ok': False, 'error': _error_code(exc)}
    finally:
        if previous is None:
            os.environ.pop('VARDNOX_DOT_KEY', None)
        elif isinstance(credential, str) and credential:
            os.environ['VARDNOX_DOT_KEY'] = previous


def _run_script_job(client, state, job):
    from . import scripts
    data = base64.b64decode(job.get('data') or '')

    def check():
        try:
            client.rpc('check')
        except RpcError as exc:
            raise NativeError(exc.code) from None

    def closed(value):
        return None

    receipt = scripts.launch(state, job.get('run_id'), job.get('row') or {}, data, check,
                             int(job.get('timeout') or 30), closed)
    contents = {}
    if receipt.get('closed'):
        output = state / 'dot-scripts' / 'runs' / str(job.get('run_id')) / 'output'
        for name, info in (receipt.get('artifacts') or {}).items():
            path = output / name
            if path.is_file() and not path.is_symlink():
                block = path.read_bytes()
                if hashlib.sha256(block).hexdigest() == info.get('sha256'):
                    contents[name] = base64.b64encode(block).decode()
    return {'ok': True, 'result': {'receipt': receipt, 'contents': contents}}


def executor_loop(role, socket_path, state_dir, *, stop=None, max_jobs=None):
    if role not in ROLES:
        raise ValueError('invalid_executor_role')
    state = Path(state_dir).expanduser().resolve()
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(state, 0o700)
    stop = stop or threading.Event()
    processed = 0
    retry = 0.5
    while not stop.is_set():
        try:
            client = _Client(socket_path, role)
        except (ConnectionError, OSError):
            if stop.wait(retry):
                break
            retry = min(retry * 2, 5)
            continue
        retry = 0.5
        try:
            while not stop.is_set():
                job = client.pull()
                if job.get('kind') == 'turn':
                    outcome = _run_turn_job(client, state, role, job)
                elif job.get('kind') == 'script' and role == 'research':
                    outcome = _run_script_job(client, state, job)
                else:
                    outcome = {'ok': False, 'error': 'invalid_job'}
                client.done(outcome.get('ok') is True, outcome.get('result'), outcome.get('error'))
                processed += 1
                if max_jobs is not None and processed >= max_jobs:
                    return processed
        except (ConnectionError, OSError):
            pass
        finally:
            client.close()
    return processed


def executor_main(role, socket_path, state_dir):
    try:
        executor_loop(role, socket_path, state_dir)
    except KeyboardInterrupt:
        return 0
    return 0
