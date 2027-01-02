#!/usr/bin/env python3
"""Credential-free raw-protocol tests for target Linux bubblewrap compatibility."""
import argparse
import base64
import json
from pathlib import Path
import runpy
import secrets
import socket
import time

PROBES = runpy.run_path(str(Path(__file__).with_name('validate_dev_isolation_linux.py')))['PROBES']


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--socket', required=True)
    parser.add_argument('--runner-uid', type=int, required=True)
    args = parser.parse_args()

    def b64(text):
        return base64.b64encode(text.encode()).decode()

    def run(name, disk=8, seconds=10, cpu=10, output=65536):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(30)
            sock.connect(args.socket)
            with sock.makefile('rb') as stream:
                def send(x):
                    sock.sendall((json.dumps(x) + '\n').encode())
                send({'type': 'hello', 'protocol': 1, 'role': 'trusted-management'})
                ready = json.loads(stream.readline())
                assert ready['ok'] and ready['runner_uid'] == args.runner_uid, ready
                send({'type': 'test_job', 'job_nonce': secrets.token_hex(16), 'seq': 1,
                      'command_id': 'probe', 'argv': ['/runtime/bin/python3', '-I', '-B', '-S', '/checks/' + name], 'files': {'vardnox/core/publish.py': b64('# baseline\n')},
                      'checks': {name: b64(PROBES[name])},
                      'limits': {'cpu': 1, 'cpu_seconds': cpu, 'memory_mb': 128,
                                 'pids': 32, 'disk_mb': disk, 'output_bytes': output},
                      'timeout_seconds': seconds, 'deadline': time.time() + 60})
                for line in stream:
                    result = json.loads(line)
                    if result['type'] in ('exit', 'refused'):
                        break
                else:
                    raise RuntimeError('no final result')
        time.sleep(.15)  # the prior server handler must release its single slot
        print(name, disk, {k: result.get(k) for k in
                           ('exit', 'signal', 'timed_out', 'closed', 'truncated', 'duration')},
              result.get('stdout', '')[:1000], result.get('stderr', '')[:250], flush=True)
        assert result['type'] == 'exit' and result['closed'], result
        return result

    PROBES['size.py'] = """import os,json
print(json.dumps({'bytes':os.statvfs('/tmp').f_blocks*os.statvfs('/tmp').f_frsize,'uid':os.getuid()}))
"""
    for mib in (4, 8, 32):
        result = run('size.py', mib)
        assert result['exit'] == 0 and json.loads(result['stdout'])['bytes'] == mib * 1024 * 1024, result
    result = run('probe_isolation.py')
    assert result['exit'] == 0, result
    body = json.loads(result['stdout'])
    assert body['tmp_write'] == 'ok:ok', body
    for key in ('dns', 'ipv4', 'ipv6', 'loopback', 'unix_socket', 'host_secret', 'home_list',
                'src_write', 'src_new', 'root_write', 'dev_write', 'shm_write'):
        assert body[key].startswith('blocked:'), (key, body[key])
    for mib in (4, 8):
        result = run('probe_disk.py', mib)
        assert result['exit'] == 4 and 'DISK-BLOCKED ' + str(mib) in result['stdout'], result
    result = run('probe_output.py', output=1024)
    assert result['truncated'] and len(result['stdout'].encode()) + len(result['stderr'].encode()) == 1024, result
    result = run('probe_pids.py')
    assert result['exit'] == 3 and 'FORK-BLOCKED' in result['stdout'], result
    result = run('probe_mem.py')
    assert result['exit'] != 0 and 'MemoryError' in result['stderr'], result
    result = run('probe_tree.py', seconds=2)
    assert result['timed_out'], result
    result = run('probe_ok.py')
    assert result['exit'] == 0, result
    body = json.loads(result['stdout'])
    # Older bwrap sets PWD to its sandbox cwd itself; it is not inherited.
    expected = {'PATH', 'LANG', 'LC_ALL', 'HOME', 'TMPDIR'}
    assert body['cwd'] == '/src' and expected <= set(body['env_keys']) <= expected | {'PWD'}, body
    print('ALL compatibility probes PASS', flush=True)


if __name__ == '__main__':
    main()
