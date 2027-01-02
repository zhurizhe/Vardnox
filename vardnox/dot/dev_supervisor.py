#!/usr/bin/env python3
"""Trusted development-test supervisor. Runs as a dedicated non-root uid.

Only stdlib. Receives fixed test job descriptions (command id, projected source
bytes, check bytes, limits) from the trusted management uid over a private
Unix socket, executes the registered command inside a fresh unprivileged
bubblewrap sandbox with no network and hard resource limits, and returns exit
code, signal and bounded output. It never accepts arbitrary argv or a shell.
"""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time

PROTOCOL = 1
MAX_LINE = 4 * 1024 * 1024
MAX_FILES = 64
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
MAX_TIMEOUT = 60
GRACE = 2.0
SAFE_NAME = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-'


def _force_rmtree(path):
    """Remove a sandbox tree whose projected files were made read-only."""
    for root, dirs, files in os.walk(path):
        try:
            os.chmod(root, 0o700)
        except OSError:
            pass
        for name in files:
            try:
                os.chmod(os.path.join(root, name), 0o600)
            except OSError:
                pass
    shutil.rmtree(path, ignore_errors=True)


class ProtocolError(Exception):
    pass


def _peer_uid(conn):
    data = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
    _, uid, _ = struct.unpack('3i', data)
    return uid


def _safe_rel(name):
    if not isinstance(name, str) or not name or len(name) > 200 or '\\' in name or '\0' in name:
        return False
    if name.startswith('/') or '..' in name.split('/'):
        return False
    parts = name.split('/')
    return all(part and all(ch in SAFE_NAME for ch in part) and part not in ('.', '..') for part in parts)


def _safe_check(name):
    return isinstance(name, str) and 0 < len(name) <= 64 and all(ch in SAFE_NAME for ch in name) \
        and name not in ('.', '..')


class Supervisor:
    def __init__(self, config):
        self.config = config
        self.client_uid = int(config['client_uid'])
        self.socket_path = config['socket']
        self.work_root = Path(config['work_root'])
        self.commands = config['commands']
        self.bwrap = config.get('bwrap', '/usr/bin/bwrap')
        self.python = config.get('python', '/usr/bin/python3')
        self.python_lib = config.get('python_lib', '/usr/lib/python3.12')
        # Optional operator-installed Node executable for fixed Python test
        # harnesses that need to run real TypeScript/JavaScript assertions.
        # The card's command remains fixed; only a root-approved binary is
        # added read-only and no package manager or host paths are mounted.
        self.node = config.get('node')
        self.node_sha256 = config.get('node_sha256')
        if self.node is not None:
            self._verify_node()

        # Prefer bubblewrap's native size option. Older versions use a
        # per-process private user/mount namespace with a kernel-sized tmpfs.
        # Never fall back to an unbounded tmpfs or a writable host directory.
        try:
            help_result = subprocess.run([self.bwrap, '--help'], stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, timeout=5, check=True)
        except (OSError, subprocess.SubprocessError):
            raise ProtocolError('isolation_unavailable') from None
        self.native_tmpfs = b'--size ' in help_result.stdout
        if not self.native_tmpfs:
            # Fixed system executables; no shell or mount command from the job.
            for executable in ('/usr/bin/unshare', '/usr/bin/mount', '/usr/bin/env', '/bin/sh'):
                if not os.path.isfile(executable) or not os.access(executable, os.X_OK):
                    raise ProtocolError('aggregate_disk_limit_unavailable')
        self.busy = threading.Lock()
        self.stop = False

    def _verify_node(self):
        path = Path(self.node)
        if not path.is_absolute() or path.is_symlink() or not path.is_file():
            raise ProtocolError('node_runtime_unavailable')
        info = path.stat()
        if (info.st_uid != 0 or info.st_mode & 0o022 or
                not isinstance(self.node_sha256, str) or
                hashlib.sha256(path.read_bytes()).hexdigest() != self.node_sha256):
            raise ProtocolError('node_runtime_mismatch')

    # ------------------------------------------------------------ sandbox run
    def _sanitize_env(self):
        return {'PATH': '/runtime/bin', 'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8',
                'HOME': '/tmp/home', 'TMPDIR': '/tmp'}

    def _limits_fn(self, limits, timeout):
        import resource

        def apply():
            cpu = max(1, int(limits.get('cpu_seconds', limits['cpu'] * int(timeout))))
            pairs = [
                (resource.RLIMIT_CPU, (cpu, cpu)),
                (resource.RLIMIT_AS, (int(limits['memory_mb']) * 1024 * 1024,) * 2),
                (resource.RLIMIT_FSIZE, (int(limits['disk_mb']) * 1024 * 1024,) * 2),
                (resource.RLIMIT_NPROC, (int(limits['pids']),) * 2),
                (resource.RLIMIT_NOFILE, (64, 64)),
                (resource.RLIMIT_CORE, (0, 0)),
            ]
            for kind, value in pairs:
                resource.setrlimit(kind, value)
        return apply

    def _write_tree(self, root, files):
        for rel, data in files.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            target.write_bytes(data)
            os.chmod(target, 0o444)
        for directory in reversed([root] + [p for p in root.rglob('*') if p.is_dir()]):
            os.chmod(directory, 0o555)

    def run_job(self, job, emit, alive=None):
        nonce = job['job_nonce']
        command = self.commands[job['command_id']]
        files = {name: base64.b64decode(value, validate=True) for name, value in job['files'].items()}
        checks = {name: base64.b64decode(value, validate=True) for name, value in job['checks'].items()}
        limits = job['limits']
        timeout = job['timeout_seconds']
        sandbox = self.work_root / ('job-' + secrets.token_hex(8))
        sandbox.mkdir(mode=0o700)
        try:
            src = sandbox / 'src'
            chk = sandbox / 'checks'
            src.mkdir(mode=0o755)
            chk.mkdir(mode=0o755)
            self._write_tree(src, files)
            self._write_tree(chk, checks)
            argv = _registered_argv(command, checks)
            bwrap = [
                self.bwrap, '--die-with-parent', '--new-session', '--unshare-all', '--cap-drop', 'ALL',
                '--proc', '/proc', '--dev', '/dev',
            ]
            scratch_bytes = str(int(limits['disk_mb']) * 1024 * 1024)
            launcher = []
            if self.native_tmpfs:
                bwrap += ['--size', scratch_bytes, '--tmpfs', '/tmp']
            else:
                scratch = sandbox / 'scratch'
                scratch.mkdir(mode=0o700)
                # The outer namespace maps only the supervisor's non-root uid
                # to namespace root. Its mounts are private and disappear with
                # the process tree. The inner bwrap still drops all capabilities.
                # Positional arguments may not become shell source. A failed
                # mount exits before bwrap can bind the empty host directory.
                launcher = [
                    '/usr/bin/unshare', '--user', '--map-root-user', '--mount',
                    '--propagation', 'private', '/bin/sh', '-c',
                    'set -eu; /usr/bin/mount -t tmpfs -o '
                    '"size=$2,nosuid,nodev,noexec,mode=0700" tmpfs "$1"; '
                    'shift 2; exec /usr/bin/env -i "$@"',
                    'vardnox-tmpfs', str(scratch), scratch_bytes,
                ]
                bwrap += ['--bind', str(scratch), '/tmp']
            bwrap += ['--dir', '/tmp/home']
            # No broad /usr bind (it includes /usr/local production code).
            # Only system libraries and the pre-registered interpreter/libs.
            for lib in ('/usr/lib', '/usr/lib64'):
                if os.path.isdir(lib):
                    bwrap += ['--ro-bind', lib, lib]
            for lib in ('/lib', '/lib64'):
                if os.path.islink(lib):
                    bwrap += ['--symlink', os.readlink(lib), lib]
                elif os.path.isdir(lib):
                    bwrap += ['--ro-bind', lib, lib]
            if not self.python_lib.startswith(('/usr/lib/', '/usr/lib64/')):
                bwrap += ['--ro-bind', self.python_lib, '/runtime/lib/' + Path(self.python_lib).name]
            if self.node is not None:
                self._verify_node()
                bwrap += ['--ro-bind', self.node, '/runtime/bin/node']
            bwrap += [
                '--ro-bind', self.python, '/runtime/bin/python3',
                '--ro-bind', str(chk), '/checks', '--ro-bind', str(src), '/src',
                # Root and /dev are themselves writable tmpfs mounts unless
                # made read-only; otherwise they bypass the /tmp aggregate cap.
                '--remount-ro', '/proc', '--remount-ro', '/dev', '--remount-ro', '/',
                '--chdir', '/src',
                '--setenv', 'PATH', '/runtime/bin', '--setenv', 'LANG', 'C.UTF-8',
                '--setenv', 'LC_ALL', 'C.UTF-8', '--setenv', 'HOME', '/tmp/home',
                '--setenv', 'TMPDIR', '/tmp', '--',
            ]
            proc = subprocess.Popen(launcher + bwrap + argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, env={},
                                    start_new_session=True, preexec_fn=self._limits_fn(limits, timeout))
            started = time.monotonic()
            emit({'type': 'started', 'job_nonce': nonce, 'seq': job['seq'], 'pid': proc.pid})
            done = threading.Event()
            result = {}
            output_lock = threading.Lock()
            output_left = int(limits['output_bytes'])

            def reader(stream, name):
                nonlocal output_left
                chunks = []
                while True:
                    block = stream.read(4096)
                    if not block:
                        break
                    with output_lock:
                        take = block[:output_left]
                        output_left -= len(take)
                        if len(take) < len(block):
                            result['truncated'] = True
                    if take:
                        chunks.append(take)
                result[name] = chunks

            threads = [threading.Thread(target=reader, args=(proc.stdout, 'stdout'), daemon=True),
                       threading.Thread(target=reader, args=(proc.stderr, 'stderr'), daemon=True)]
            for t in threads:
                t.start()
            timed_out = False
            lost = False
            deadline = started + timeout
            while proc.poll() is None and time.monotonic() < deadline:
                emit({'type': 'heartbeat', 'job_nonce': nonce, 'seq': job['seq'],
                      'elapsed': round(time.monotonic() - started, 3)})
                if alive is not None and not alive():
                    # Trusted connection gone: stop the whole sandbox immediately.
                    lost = True
                    self._stop(proc)
                    break
                time.sleep(0.5)
            if proc.poll() is None:
                timed_out = True
                self._stop(proc)
            proc.wait()
            for t in threads:
                t.join(timeout=1.5)
            closed = self._group_gone(proc.pid)
            duration = round(time.monotonic() - started, 3)
            returncode = proc.returncode
            out = b''.join(result.get('stdout', []))
            err = b''.join(result.get('stderr', []))
            return {'type': 'exit', 'job_nonce': nonce, 'seq': job['seq'],
                    'exit': returncode if returncode is not None and returncode >= 0 else None,
                    'signal': -returncode if returncode is not None and returncode < 0 else None,
                    'timed_out': timed_out, 'lost': lost, 'truncated': bool(result.get('truncated')),
                    'closed': closed, 'duration': duration,
                    'stdout': out.decode('utf-8', 'replace'), 'stderr': err.decode('utf-8', 'replace'),
                    'runner': 'isolated_bwrap', 'isolated': True}
        finally:
            _force_rmtree(sandbox)

    def _stop(self, proc):
        for sig, grace in ((signal.SIGTERM, GRACE), (signal.SIGKILL, 3.0)):
            try:
                os.killpg(proc.pid, sig)
            except OSError:
                pass
            end = time.monotonic() + grace
            while time.monotonic() < end:
                if proc.poll() is not None:
                    return
                time.sleep(0.05)

    def _group_gone(self, pgid):
        try:
            os.killpg(pgid, 0)
            return False
        except ProcessLookupError:
            return True
        except OSError:
            return True


def _send(conn, message):
    data = json.dumps(message, ensure_ascii=False, allow_nan=False).encode() + b'\n'
    conn.sendall(data)


def _recv(conn, buffer):
    while True:
        index = buffer.find(b'\n')
        if index >= 0:
            line = bytes(buffer[:index])
            del buffer[:index + 1]
            if len(line) > MAX_LINE:
                raise ProtocolError('too_large')
            try:
                message = json.loads(line)
            except (ValueError, RecursionError):
                raise ProtocolError('invalid_json') from None
            if not isinstance(message, dict):
                raise ProtocolError('invalid_message')
            return message
        if len(buffer) > MAX_LINE:
            raise ProtocolError('too_large')
        chunk = conn.recv(65536)
        if not chunk:
            raise ProtocolError('closed')
        buffer.extend(chunk)


def _registered_argv(command, checks):
    argv = list(command['argv'])
    if any('{check}' in item for item in argv):
        if len(checks) != 1:
            raise ProtocolError('check_placeholder_ambiguous')
        name = next(iter(checks))
        argv = [item.replace('{check}', name) for item in argv]
    return argv


def _validate_job(job, commands):
    if job.get('type') != 'test_job':
        raise ProtocolError('invalid_type')
    nonce = job.get('job_nonce')
    if not isinstance(nonce, str) or len(nonce) != 32 or any(c not in '0123456789abcdef' for c in nonce):
        raise ProtocolError('invalid_nonce')
    if type(job.get('seq')) is not int or job['seq'] < 1:
        raise ProtocolError('invalid_seq')
    if job.get('command_id') not in commands:
        raise ProtocolError('unknown_command')
    if type(job.get('timeout_seconds')) is not int or not 1 <= job['timeout_seconds'] <= MAX_TIMEOUT:
        raise ProtocolError('invalid_timeout')
    files = job.get('files')
    checks = job.get('checks')
    if not isinstance(files, dict) or not 0 < len(files) <= MAX_FILES:
        raise ProtocolError('invalid_files')
    if not isinstance(checks, dict) or not 0 < len(checks) <= 8:
        raise ProtocolError('invalid_checks')
    total = 0
    for name, value in files.items():
        if not _safe_rel(name) or not isinstance(value, str):
            raise ProtocolError('invalid_files')
        try:
            raw = base64.b64decode(value, validate=True)
        except (ValueError, TypeError):
            raise ProtocolError('invalid_files') from None
        if len(raw) > MAX_FILE_BYTES:
            raise ProtocolError('file_too_large')
        total += len(raw)
    if total > MAX_TOTAL_BYTES:
        raise ProtocolError('too_large')
    for name, value in checks.items():
        if not _safe_check(name) or not isinstance(value, str):
            raise ProtocolError('invalid_checks')
        try:
            raw = base64.b64decode(value, validate=True)
        except (ValueError, TypeError):
            raise ProtocolError('invalid_checks') from None
        if len(raw) > MAX_FILE_BYTES:
            raise ProtocolError('check_too_large')
    # An ID alone is insufficient: the sealed task card and the fixed
    # supervisor catalog must describe the same test command.
    if job.get('argv') != _registered_argv(commands[job['command_id']], checks):
        raise ProtocolError('command_argv_mismatch')
    limits = job.get('limits')
    if not isinstance(limits, dict) or set(limits) != {'cpu', 'cpu_seconds', 'memory_mb', 'pids', 'disk_mb', 'output_bytes'}:
        raise ProtocolError('invalid_limits')
    ceilings = {'cpu': 4, 'cpu_seconds': 7200, 'memory_mb': 2048,
                'pids': 128, 'disk_mb': 256, 'output_bytes': 256 * 1024}
    for key, value in limits.items():
        if type(value) is not int or not 0 < value <= ceilings[key]:
            raise ProtocolError('invalid_limits')
    return job


def serve(socket_path, config, ready_fd=None):
    supervisor = Supervisor(config)
    if os.path.lexists(socket_path):
        os.unlink(socket_path)
    parent = Path(socket_path).parent
    parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(socket_path)
    os.chmod(socket_path, 0o666)
    listener.listen(4)
    if ready_fd is not None:
        os.write(ready_fd, b'ready\n')
        os.close(ready_fd)
    try:
        while True:
            conn, _ = listener.accept()
            threading.Thread(target=handle, args=(supervisor, conn), daemon=True).start()
    finally:
        listener.close()


def handle(supervisor, conn):
    try:
        uid = _peer_uid(conn)
        conn.settimeout(10)
        if uid != supervisor.client_uid:
            _send(conn, {'type': 'ready', 'ok': False, 'error': 'forbidden'})
            return
        if not supervisor.busy.acquire(blocking=False):
            _send(conn, {'type': 'ready', 'ok': False, 'error': 'busy'})
            return
        try:
            conn.settimeout(None)
            buffer = bytearray()
            hello = _recv(conn, buffer)
            if (hello.get('type') != 'hello' or hello.get('protocol') != PROTOCOL
                    or hello.get('role') != 'trusted-management'):
                _send(conn, {'type': 'ready', 'ok': False, 'error': 'protocol_mismatch'})
                return
            _send(conn, {'type': 'ready', 'ok': True, 'protocol': PROTOCOL,
                         'runner_uid': os.getuid(), 'server_pid': os.getpid()})
            job = _recv(conn, buffer)
            job = _validate_job(job, supervisor.commands)
            if job.get('deadline') is not None and (type(job['deadline']) not in (int, float)
                                                    or job['deadline'] <= time.time()):
                _send(conn, {'type': 'refused', 'job_nonce': job['job_nonce'], 'reason': 'deadline'})
                return
            def emit(message):
                try:
                    _send(conn, message)
                except OSError:
                    pass
            import select as _select

            def alive():
                try:
                    readable, _, _ = _select.select([conn], [], [], 0)
                    if readable:
                        return bool(conn.recv(1, socket.MSG_PEEK))
                    return True
                except OSError:
                    return False

            result = supervisor.run_job(job, emit, alive=alive)
            _send(conn, result)
        finally:
            supervisor.busy.release()
    except ProtocolError as exc:
        try:
            _send(conn, {'type': 'error', 'error': str(exc)})
        except OSError:
            pass
    except (OSError, ValueError):
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    args = parser.parse_args(argv)
    config = json.loads(Path(args.config).read_text())
    ready_fd = None
    if os.environ.get('LISTEN_FDS'):
        ready_fd = 3
    serve(config['socket'], config, ready_fd=ready_fd)
    return 0


if __name__ == '__main__':
    sys.exit(main())
