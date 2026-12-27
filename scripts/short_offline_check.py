#!/usr/bin/env python3
"""Linux-only, bounded two-call offline scheduler check. Run in an isolated unit."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback

STUB = """#!/usr/bin/python3
import sys, os, json, fcntl, time
from pathlib import Path
r = Path(__file__).resolve().parent
if sys.argv[1:] == ['--version']:
    print('codex-cli offline-short')
elif sys.argv[1:] == ['exec', '--help']:
    print('--ephemeral --sandbox --skip-git-repo-check --output-last-message')
else:
    assert sys.argv[1] == 'exec'
    assert sys.stdin.read().strip().endswith('SHORT_PERIODIC')
    with (r / 'calls.jsonl').open('a+') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        if len(f.readlines()) >= 2:
            sys.exit(9)
        f.write(json.dumps({'pid': os.getpid(), 'wall': time.time()}) + '\\n')
        f.flush()
        os.fsync(f.fileno())
    Path(sys.argv[-2]).write_text('OFFLINE_OK SHORT_PERIODIC')
"""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--binary', required=True, type=Path)
    parser.add_argument('--evidence-parent', required=True, type=Path)
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    os.umask(0o077)
    root = Path(tempfile.mkdtemp(prefix='vardnox-short-retry-', dir=args.evidence_parent))
    home = root / 'instance'
    stub = root / 'stub'
    env = {'HOME': str(root), 'PATH': '/usr/bin:/bin', 'LC_ALL': 'C.UTF-8', 'TZ': 'UTC'}
    report = {'root': str(root), 'passed': False, 'scope': 'two offline periods only'}
    samples = []
    worker = None

    def save(name, value):
        (root / name).write_text(json.dumps(value, indent=2))

    def cli(*words):
        return subprocess.run([str(binary), '--home', str(home), *words], env=env,
                              check=True, capture_output=True, text=True, timeout=15).stdout

    def inspect():
        with sqlite3.connect((home / 'tasks/state.sqlite3').as_uri() + '?mode=ro', uri=True) as db:
            db.row_factory = sqlite3.Row
            def rows(query):
                return [dict(row) for row in db.execute(query)]
            return {'tasks': rows('SELECT id,task,due,status,schedule_id,result,error_code FROM tasks ORDER BY id'),
                    'attempts': rows('SELECT * FROM call_attempts ORDER BY task_id'),
                    'days': rows('SELECT * FROM policy_days ORDER BY day'),
                    'schedules': rows('SELECT * FROM schedules ORDER BY id'),
                    'integrity': db.execute('PRAGMA quick_check').fetchone()[0]}

    def raw():
        return time.clock_gettime(time.CLOCK_MONOTONIC_RAW)

    try:
        stub.write_text(STUB)
        stub.chmod(0o700)
        cli('init', '--harness-executable', str(stub))
        (home / 'config.toml').write_text(
            'execution_enabled = true\ntimeout_seconds = 30\n[harness]\nname = "codex"\nexecutable = '
            + json.dumps(str(stub)) + '\n[browser]\nenabled = false\n[policy]\nfailure_threshold = 3\ndaily_call_limit = 2\n')
        cli('schedule', 'add', 'SHORT_PERIODIC', '--every', '60')
        initial = inspect()
        save('initial.json', initial)
        start = raw()
        wall = time.time()
        with (root / 'worker.log').open('xb') as log:
            worker = subprocess.Popen([str(binary), '--home', str(home), 'work', '--execute'],
                                      env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                while raw() - start < 135:
                    if worker.poll() is not None:
                        raise RuntimeError('worker exited early')
                    proc = Path('/proc') / str(worker.pid)
                    fields = dict(line.split(':', 1) for line in (proc / 'status').read_text().splitlines() if ':' in line)
                    samples.append({'raw_elapsed': round(raw() - start, 2), 'wall': time.time(),
                                    'pid': worker.pid, 'rss': fields.get('VmRSS', '').strip(),
                                    'threads': fields['Threads'].strip(), 'fd': len(list((proc / 'fd').iterdir())),
                                    **inspect()})
                    if any(t['status'] in ('failed', 'interrupted') for t in samples[-1]['tasks']):
                        raise RuntimeError('task failed')
                    time.sleep(5)
            finally:
                if worker.poll() is None:
                    os.killpg(worker.pid, signal.SIGTERM)
                    try:
                        worker.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        os.killpg(worker.pid, signal.SIGKILL)
                        worker.wait()
        state = inspect()
        calls = [json.loads(line) for line in (root / 'calls.jsonl').read_text().splitlines()] if (root / 'calls.jsonl').exists() else []
        tasks, attempts, days, schedules = (state[k] for k in ('tasks', 'attempts', 'days', 'schedules'))
        with (home / 'runtime/worker.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        due = initial['schedules'][0]['next_due']
        checks = {
            'two_successes': len(tasks) == 2 and all(t['status'] == 'succeeded' and t['result'] == 'OFFLINE_OK SHORT_PERIODIC' for t in tasks),
            'unique_ledger': len(attempts) == 2 and [a['task_id'] for a in attempts] == [t['id'] for t in tasks],
            'daily_usage': sum(d['used'] for d in days) == 2,
            'calls': len(calls) == 2 and len({c['pid'] for c in calls}) == 2,
            'schedule': len(schedules) == 1 and all(t['schedule_id'] == schedules[0]['id'] and t['task'] == 'SHORT_PERIODIC' for t in tasks),
            'due_times': len(tasks) == 2 and due <= tasks[0]['due'] < due + 60 and due + 60 <= tasks[1]['due'] < due + 120,
            'integrity': state['integrity'] == 'ok',
            'worker_stopped': worker.poll() is not None and not Path('/proc', str(worker.pid)).exists(),
            'lock_reacquired': True,
            'same_worker': bool(samples) and len({s['pid'] for s in samples}) == 1,
        }
        report.update(passed=all(checks.values()), checks=checks, state=state, calls=calls,
                      raw_seconds=round(raw() - start, 2), wall_seconds=round(time.time() - wall, 2),
                      worker_exit=worker.returncode, samples=len(samples),
                      first=samples[0] if samples else None, last=samples[-1] if samples else None,
                      managed_files=[str(p.relative_to(home)) for p in (home / 'runtime').rglob('*') if p.is_file()])
    except Exception:
        report['error'] = traceback.format_exc()
    finally:
        save('samples.json', samples)
        save('summary.json', report)
        print(json.dumps(report), flush=True)
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
