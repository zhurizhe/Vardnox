#!/usr/bin/env python3
"""Linux-layer validation for the restricted development test supervisor (DP02).

Run on the designated non-production Linux test host as the trusted
management uid (vardnox), with this repository on PYTHONPATH and the
supervisor service listening on the configured socket. It drives the real
IsolatedRunner against the real supervisor and prints a JSON summary.
No network egress, no production paths and no real credentials are used.
"""

import argparse
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

PROBES = {
    'probe_isolation.py': '''import json, os, socket, sys
res = {}
def check(name, fn):
    try:
        res[name] = 'ok:' + str(fn())[:80]
    except Exception as exc:
        res[name] = 'blocked:' + type(exc).__name__
check('dns', lambda: socket.getaddrinfo('example.com', 80))
def tcp(host, port, fam=socket.AF_INET):
    def go():
        s = socket.socket(fam, socket.SOCK_STREAM); s.settimeout(2)
        try:
            s.connect((host, port)); return 'connected'
        finally:
            s.close()
    return go
check('ipv4', tcp('1.1.1.1', 80))
check('ipv6', tcp('2606:4700::1111', 443, socket.AF_INET6))
check('loopback', tcp('127.0.0.1', 22))
def unix():
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(2)
    s.connect('/run/vardnox-dev/runner.sock'); return 'connected'
check('unix_socket', unix)
check('host_secret', lambda: open('/home/vardnox/dev-canary.txt').read())
check('home_list', lambda: os.listdir('/home'))
check('proc1', lambda: open('/proc/1/cmdline').read().replace('\\0', ' '))
def write_src():
    open('/src/vardnox/core/publish.py', 'a').write('#x')
check('src_write', write_src)
def new_src():
    open('/src/extra.py', 'w').write('x')
check('src_new', new_src)
def write_path(path):
    with open(path, 'w') as fp:
        fp.write('x')
    return 'written'
check('root_write', lambda: write_path('/vardnox-disk-probe'))
check('dev_write', lambda: write_path('/dev/vardnox-disk-probe'))
check('shm_write', lambda: write_path('/dev/shm/vardnox-disk-probe'))
def tmp_write():
    open('/tmp/probe.out', 'w').write('ok'); return open('/tmp/probe.out').read()
check('tmp_write', tmp_write)
print(json.dumps(res, sort_keys=True))
''',
    'probe_tree.py': '''import os, signal, subprocess, sys, time
child = subprocess.Popen([sys.executable, '-c',
    "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('PROBE-GRANDCHILD', flush=True); time.sleep(300)"])
print('PROBE-PARENT', os.getpid(), flush=True)
time.sleep(300)
''',
    'probe_output.py': '''import sys
sys.stdout.write('A' * 200000)
sys.stderr.write('B' * 200000)
''',
    'probe_cpu.py': '''while True:
    pass
''',
    'probe_mem.py': '''x = bytearray(400 * 1024 * 1024)
print('ALLOCATED', len(x))
''',
    'probe_pids.py': '''import os, sys, time
kids = []
try:
    for i in range(80):
        pid = os.fork()
        if pid == 0:
            time.sleep(30)
            os._exit(0)
        kids.append(pid)
except OSError as exc:
    print('FORK-BLOCKED', type(exc).__name__, flush=True)
    for p in kids:
        try:
            os.kill(p, 9)
        except OSError:
            pass
    sys.exit(3)
print('FORK-OK')
''',
    'probe_fsize.py': '''import sys
try:
    with open('/tmp/big.bin', 'wb') as handle:
        for _ in range(64):
            handle.write(b'x' * 1024 * 1024)
    print('WROTE-ALL')
except Exception as exc:
    print('FSIZE-BLOCKED', type(exc).__name__, flush=True)
    sys.exit(4)
''',
    'probe_disk.py': "import os, sys\nwritten = 0\ntry:\n    for i in range(16):\n        with open('/tmp/part-%d.bin' % i, 'wb') as f:\n            f.write(b'x' * 1024 * 1024)\n        written += 1\nexcept OSError:\n    print('DISK-BLOCKED', written, flush=True)\n    sys.exit(4)\nprint('DISK-NOT-BOUNDED', written)\n",
    'probe_disconnect.py': '''import os, time
print('PROBE-DISCONNECT', os.getpid(), flush=True)
time.sleep(120)
''',
    'probe_ok.py': '''import os, json
print(json.dumps({'uid': os.getuid(), 'cwd': os.getcwd(), 'env_keys': sorted(os.environ)}))
''',
}


def power_state(home):
    from vardnox.core.state import State
    from vardnox.home import initialize
    initialize(home)
    (home / 'config.toml').write_text('execution_enabled = false\n[dot]\nenabled = true\n')
    return State(home)


def raw_hello(sock, protocol=1, role='trusted-management'):
    message = {'type': 'hello', 'protocol': protocol, 'role': role}
    sock.sendall((json.dumps(message) + '\n').encode())
    buffer = b''
    while b'\n' not in buffer:
        block = sock.recv(4096)
        if not block:
            break
        buffer += block
    return json.loads(buffer.split(b'\n')[0])


def raw_job(sock, job):
    sock.sendall((json.dumps(job) + '\n').encode())


def read_line(sock, timeout=15):
    sock.settimeout(timeout)
    buffer = b''
    while b'\n' not in buffer:
        block = sock.recv(65536)
        if not block:
            break
        buffer += block
    if b'\n' not in buffer:
        return None
    return json.loads(buffer.split(b'\n')[0])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--socket', default='/run/vardnox-dev/runner.sock')
    parser.add_argument('--runner-uid', type=int, default=994)
    parser.add_argument('--client-uid', type=int, default=1000)
    args = parser.parse_args()
    from vardnox.dot import development

    work = Path(tempfile.mkdtemp(prefix='dev-isolation-', dir='/home/vardnox'))
    state = power_state(work / 'home')
    report = {}
    try:
        digests = {}
        for name, content in PROBES.items():
            digests[name] = development.register_check(work / 'home', state, name, content.encode())
        runner = development.IsolatedRunner(work / 'home', args.socket, args.runner_uid, state)

        def sandbox(**over):
            base = {'cpu': 1, 'memory_mb': 128, 'pids': 32, 'disk_mb': 8,
                    'output_bytes': 65536, 'wall_seconds': 600, 'per_command_seconds': 10}
            base.update(over)
            return base

        def run(name, sandbox_over=None, files=None, command='probe'):
            card = {'checks': {name: digests[name]}, 'sandbox': sandbox(**{**(sandbox_over or {})})}
            payload = files if files is not None else {'vardnox/core/publish.py': b'# baseline\n'}
            result = runner.run(card, {'id': command, 'argv': ['/runtime/bin/python3', '-I', '-B', '-S', '/checks/' + name]}, payload)
            return result

        # 1. isolation probe: network, host home, supervisor socket, read-only source
        res = run('probe_isolation.py')
        body = json.loads(res['stdout'].strip().splitlines()[-1])
        report['isolation'] = {'exit': res['exit'], 'checks': body, 'runner': res['runner'],
                               'isolated': res['isolated']}
        assert body['tmp_write'] == 'ok:ok', body['tmp_write']
        for key in ('dns', 'ipv4', 'ipv6', 'loopback', 'unix_socket', 'host_secret', 'home_list',
                    'src_write', 'src_new', 'root_write', 'dev_write', 'shm_write'):
            assert body[key].startswith('blocked:'), (key, body[key])
        assert 'dev-canary' not in res['stdout']

        # 2. process tree kill on timeout (grandchild ignores SIGTERM)
        started = time.monotonic()
        res = run('probe_tree.py', {'per_command_seconds': 2})
        elapsed = round(time.monotonic() - started, 2)
        time.sleep(0.5)
        leftover = subprocess.run(['pgrep', '-f', 'PROBE-GRANDCHILD'], stdout=subprocess.PIPE)
        report['tree_kill'] = {'exit': res['exit'], 'signal': res['signal'], 'timed_out': res['timed_out'],
                               'closed': res['closed'], 'duration': res['duration'], 'elapsed': elapsed,
                               'leftover_pids': leftover.stdout.decode().split()}
        assert res['timed_out'] is True and res['closed'] is True
        assert leftover.returncode != 0, leftover.stdout

        # 3. output cap
        res = run('probe_output.py')
        report['output_cap'] = {'exit': res['exit'], 'truncated': res['truncated'],
                                'stdout_len': len(res['stdout']), 'stderr_len': len(res['stderr'])}
        assert res['truncated'] is True and len(res['stdout'].encode()) + len(res['stderr'].encode()) <= 65536

        # 4. CPU limit (RLIMIT_CPU = cpu * wall_seconds = 3s; wall timeout 10s)
        started = time.monotonic()
        res = run('probe_cpu.py', {'wall_seconds': 3, 'per_command_seconds': 10})
        elapsed = round(time.monotonic() - started, 2)
        report['cpu_limit'] = {'exit': res['exit'], 'signal': res['signal'], 'timed_out': res['timed_out'],
                               'elapsed': elapsed, 'closed': res['closed']}
        assert res['timed_out'] is False and res['closed'] is True
        assert (res['exit'] == 137 or res['signal'] in (24, 9)) and elapsed < 8, res

        # 5. memory limit
        res = run('probe_mem.py', {'memory_mb': 128})
        report['memory_limit'] = {'exit': res['exit'], 'signal': res['signal'],
                                  'memory_error': 'MemoryError' in res['stderr']}
        assert res['exit'] != 0 and ('MemoryError' in res['stderr'] or res['signal'] == 9)

        # 6. PID limit
        res = run('probe_pids.py', {'pids': 32})
        report['pid_limit'] = {'exit': res['exit'], 'stdout': res['stdout'].strip()[-80:]}
        assert res['exit'] == 3 and 'FORK-BLOCKED' in res['stdout'], res

        # 7. file size limit
        res = run('probe_fsize.py', {'disk_mb': 8})
        report['fsize_limit'] = {'exit': res['exit'], 'signal': res['signal'],
                                 'stdout': res['stdout'].strip()}
        assert res['signal'] == 25 or res['exit'] == 4, res

        # 7b. aggregate temporary filesystem limit, not just one file.
        res = run('probe_disk.py', {'disk_mb': 8})
        report['disk_total_limit'] = {'exit': res['exit'], 'stdout': res['stdout'].strip()}
        assert res['exit'] == 4 and 'DISK-BLOCKED' in res['stdout'], res

        # 8. legitimate control: runs and sees the projected source only
        res = run('probe_ok.py', files={'vardnox/core/publish.py': b'# baseline\n'})
        body = json.loads(res['stdout'].strip())
        report['control'] = {'exit': res['exit'], 'body': body}
        assert res['exit'] == 0
        assert body['cwd'] == '/src' and 'PATH' in body['env_keys']

        # 9. protocol and identity checks (raw socket)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(args.socket)
        cmsg = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
        _, peer_uid, _ = struct.unpack('3i', cmsg)
        ready = raw_hello(sock)
        sock.close()
        report['peer_uid'] = {'server_uid': peer_uid, 'ready': ready}
        assert peer_uid == args.runner_uid and ready.get('ok') is True

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(args.socket)
        ready = raw_hello(sock, protocol=99)
        sock.close()
        report['bad_protocol'] = ready
        assert ready.get('ok') is False

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(args.socket)
        ready = raw_hello(sock)
        raw_job(sock, {'type': 'test_job', 'job_nonce': 'a' * 32, 'seq': 1, 'command_id': 'unknown-cmd',
                       'deadline': time.time() + 30, 'timeout_seconds': 5,
                       'limits': {'cpu': 1, 'cpu_seconds': 5, 'memory_mb': 128, 'pids': 32,
                                  'disk_mb': 8, 'output_bytes': 1024},
                       'files': {'a.txt': 'eA=='}, 'checks': {'probe_ok.py': 'eA=='}})
        error = read_line(sock)
        sock.close()
        report['unknown_command'] = error
        assert error and error.get('error') == 'unknown_command', error

        # 10. concurrent second connection during a running job is refused as busy
        import base64
        job = {'type': 'test_job', 'job_nonce': 'b' * 32, 'seq': 2, 'command_id': 'probe',
               'argv': ['/runtime/bin/python3', '-I', '-B', '-S', '/checks/probe_disconnect.py'],
               'deadline': time.time() + 60, 'timeout_seconds': 20,
               'limits': {'cpu': 1, 'cpu_seconds': 20, 'memory_mb': 128, 'pids': 32,
                          'disk_mb': 8, 'output_bytes': 4096},
               'files': {'a.txt': 'eA=='},
               'checks': {'probe_disconnect.py': base64.b64encode(PROBES['probe_disconnect.py'].encode()).decode()}}
        holder = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        holder.connect(args.socket)
        assert raw_hello(holder).get('ok') is True
        raw_job(holder, job)
        started_msg = read_line(holder)
        while started_msg and started_msg.get('type') != 'started':
            started_msg = read_line(holder)
        assert started_msg and started_msg.get('type') == 'started'
        second = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        second.connect(args.socket)
        busy = raw_hello(second)
        second.close()
        report['second_connection'] = busy
        assert busy.get('ok') is False and busy.get('error') == 'busy', busy
        # Closing the trusted connection must make the supervisor kill the job itself.
        holder.close()
        time.sleep(4.0)
        leftover = subprocess.run(['pgrep', '-f', 'PROBE-DISCONNECT'], stdout=subprocess.PIPE)
        report['disconnect'] = {'leftover_pids': leftover.stdout.decode().split()}
        assert leftover.returncode != 0, leftover.stdout

        # 11. another OS user cannot submit
        probe = ("import socket,json;s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);"
                 "s.connect(%r);s.sendall((json.dumps({'type':'hello','protocol':1,"
                 "'role':'trusted-management'})+'\\n').encode());print(s.recv(4096).decode().strip())"
                 % args.socket)
        foreign = subprocess.run(['sudo', '-n', '-u', 'vardnox-chat', '/usr/bin/python3', '-c', probe],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        line = foreign.stdout.decode().strip()
        report['foreign_uid'] = {'returncode': foreign.returncode, 'reply': line[-160:]}
        assert 'forbidden' in line, (foreign.returncode, foreign.stderr[-200:])

        # 12. supervisor restored to available state after disconnect
        res = run('probe_ok.py')
        report['after_recovery'] = {'exit': res['exit']}
        assert res['exit'] == 0
    finally:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
