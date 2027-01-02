#!/usr/bin/env python3
"""DX27 live run: one real free-route model repair of the historical preflight defect.

Runs on the designated Linux test host with a fresh isolated Dot home, the
installed development supervisor and an approved free route. The model only
gets the four narrow tools; the fix itself is produced by the model.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

from vardnox.core.governance import read_config  # noqa: E402
from vardnox.core.state import State  # noqa: E402
from vardnox.dot import background, development, store  # noqa: E402
from vardnox.dot.tools import Toolbox  # noqa: E402
from vardnox.home import initialize  # noqa: E402

BASELINE_COMMIT = '10d10abc87ea8feb9e7959fa965164b72fe3a672'
RULE_HASHES = {
    'CONSTITUTION.md': ('v1.2', '5b057820e7f65764c35824a399d17117736eca576417381dddfc0d8237d64951'),
    'DISPATCH_PROTOCOL.md': ('v1.3', '005e9c4d26e48ffa6c5b675d9e92994ba2f1069b66d31381a6e295ecda3b26cd'),
    'DEVELOPMENT_CONSTITUTION.md': ('v1.5-trial', '881f7db233168045c0f272310cb11c19d12bbd4b7d223b8557247e92804921ac'),
}
PROOF_TEXT = ('vardnox dot-acceptance-2027-01-01 T22: single approved free route kado '
              '(billing=free, base_url=https://api.kado.so/v1) on the isolated Linux test host')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--home', required=True)
    parser.add_argument('--mirror', required=True)
    parser.add_argument('--fixture', required=True)
    parser.add_argument('--review-decision', choices=['accepted', 'rejected'], help='Trusted operator decision, not model self-report; omit for replay only')
    parser.add_argument('--rules-dir', required=True, help='Trusted private directory with approved originals and manifest.json')
    parser.add_argument('--runner-socket', default='/run/vardnox-dev/runner.sock')
    parser.add_argument('--runner-uid', type=int, default=994)
    parser.add_argument('--python', default='/usr/bin/python3.12')
    parser.add_argument('--model', default='kado')
    parser.add_argument('--base-url', default='https://api.kado.so/v1')
    parser.add_argument('--out', required=True)
    parser.add_argument('--max-turns', type=int, default=3)
    parser.add_argument('--requests', type=int, default=120)
    parser.add_argument('--tokens', type=int, default=5000000)
    args = parser.parse_args()

    proof_records = json.loads((Path(args.rules_dir) / 'route-proofs.json').read_text())
    approved = [record for record in proof_records
                if record.get('id') == args.model and record.get('model') == args.model
                and record.get('base_url') == args.base_url and record.get('billing') == 'free'
                and record.get('proof_digest') == sha(PROOF_TEXT.encode())
                and record.get('proof_expires', 0) > time.time()]
    if len(approved) != 1:
        raise SystemExit('approved proof not available; no model call')
    home = Path(args.home).resolve()
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    initialize(home)
    config = f'''execution_enabled = true
timeout_seconds = 180
[dot]
enabled = true
model = "{args.model}"
base_url = "{args.base_url}"
billing = "free"
permissions = ["tasks", "schedules", "development"]
[dot.development]
enabled = true
runner_socket = "{args.runner_socket}"
runner_uid = {args.runner_uid}
rules_dir = {json.dumps(str(Path(args.rules_dir).resolve()))}
[harness]
name = "codex"
executable = "/home/vardnox/.local/bin/codex"
[policy]
daily_call_limit = 20
'''
    (home / 'config.toml').write_text(config)
    os.chmod(home / 'config.toml', 0o600)
    state = State(home)
    try:
        repo = development.register_repo(home, state, 'historical-preflight', args.mirror,
                                         source_commit=BASELINE_COMMIT)
        check_bytes = Path(args.fixture).read_bytes()
        check_digest = development.register_check(home, state, 'preflight_cases.py', check_bytes)
        python = Path(args.python)
        now = int(time.time())
        ident = store.local_input(home, state, '授权开发修复 preflight 字节限制', scope='main')
        state.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (ident,))
        request = dict(state.db.execute('SELECT * FROM dot_inbox WHERE id=?', (ident,)).fetchone())

        def command(ident_, suffix, baseline, candidate):
            return {'id': ident_, 'cwd': '/src',
                    'argv': ['/runtime/bin/python3', '-I', '-B', '-S', '/checks/preflight_cases.py', *suffix],
                    'baseline': baseline, 'candidate': candidate}

        spec = {
            'authorization': {'ref': 'live:dx27', 'branch': str(request['branch']),
                              'event_id': request['event_id']},
            'repo': {'repo_id': 'historical-preflight', 'commit': repo['commit_sha'],
                     'tree': repo['tree_sha'], 'source_commit': BASELINE_COMMIT},
            'goal': '让 preflight 识别 UTF-8 字节上限规则：正文「汉a」（2 字符、4 字节）在 body_max_bytes=3 时应报 exceeds_body_max_bytes actual=4 limit=3',
            'expected': '返回 issues 含 exceeds_body_max_bytes(field=body,actual=4,limit=3)，write_permit 仍为 none；缺正文计数时返回 unverified；非法上限拒绝；旧字符规则不变',
            'reproduce': '基线在 body_max_bytes=3 时把规则当成未知键，报 invalid_rules',
            'preserved': 'max_chars 旧字符规则、标题字节限制、缺计数缓存区分与重复不增账均保持',
            'read_files': ['vardnox/__init__.py', 'vardnox/core/__init__.py',
                           'vardnox/core/capabilities.py', 'vardnox/core/publish.py'],
            'write_files': ['vardnox/core/publish.py'],
            'export_files': ['vardnox/core/publish.py'],
            'denied': ['git 历史', '网络', '真实数据', '提交与对外发送', '其他文件'],
            'limits': {'max_files': 1, 'max_patch_bytes': 24576},
            'checks': {'preflight_cases.py': check_digest},
            'runtime': {'python': str(python), 'sha256': sha(python.read_bytes())},
            'commands': [
                command('repro', ['Preflight.test_reproduce'],
                        {'exit': 1, 'stdout_contains': ['test_reproduce', 'invalid_rules']},
                        {'exit': 0, 'stdout_contains': ['test_reproduce', 'OK']}),
                command('adjacent', ['Preflight.test_character_rule_unchanged'],
                        {'exit': 0, 'stdout_contains': ['test_character_rule_unchanged', 'OK']},
                        {'exit': 0, 'stdout_contains': ['test_character_rule_unchanged', 'OK']}),
                command('target', [],
                        {'exit': 1, 'stdout_contains': ['FAILED']},
                        {'exit': 0, 'stdout_contains': ['Ran 5 tests', 'OK']}),
            ],
            'sandbox': {'cpu': 1, 'memory_mb': 512, 'pids': 32, 'disk_mb': 32,
                        'output_bytes': 65536, 'wall_seconds': 600, 'per_command_seconds': 10},
            'budget': {'priority': 'normal', 'not_before': now, 'deadline': now + 1800,
                       'model_turns': args.max_turns, 'requests': args.requests,
                       'tokens': args.tokens, 'cost_limit': 0},
            'rules': [{'id': name, 'version': version, 'sha256': digest}
                      for name, (version, digest) in RULE_HASHES.items()],
            'routes': approved,
            'reviewer': 'dot-independent',
        }
        card = development.prepare_card(home, state, request['owner'], 'main', spec)
        box = Toolbox(home, state, request['owner'], 'main', inbox_id=ident, branch=request['branch'])
        submitted = box.dispatch('vardnox_development_submit',
                                 {'spec_ref': card['spec_ref'], 'spec_digest': card['spec_digest']}, 'dx27-submit')
        task_id = submitted['after']['id']
        summary = {'task_id': task_id, 'spec_ref': card['spec_ref'], 'spec_digest': card['spec_digest'],
                   'repo_commit': repo['commit_sha'], 'repo_tree': repo['tree_sha'],
                   'state_db': str(home / 'tasks/state.sqlite3')}
        started = time.time()
        background.process_one(home, state)
        summary['execute_seconds'] = round(time.time() - started, 2)
        row = dict(state.db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone())
        summary['status_after_execute'] = {'status': row['status'], 'error_code': row['error_code']}
        runs = [dict(r) for r in state.db.execute('SELECT id,status,stage,error_code,result FROM dot_runs WHERE task_id=?', (task_id,))]
        summary['runs'] = runs
        evidence = state.db.execute('SELECT candidate_digest, diff, manifest FROM dot_dev_evidence WHERE task_id=?',
                                    (task_id,)).fetchone()
        if evidence is not None:
            summary['candidate_digest'] = evidence['candidate_digest']
            summary['diff'] = evidence['diff']
            summary['diff_lines'] = evidence['diff'].count('\n')
        # Model reports and observed upstream usage.
        usage = Toolbox(home, state, request['owner'], 'main').usage(task_id=task_id)
        summary['usage'] = {'reservations': usage['reservations'],
                            'attempts': [{'outcome': a['outcome'], 'error_code': a['error_code']} for a in usage['local_attempts']]}
        upstream = usage.get('upstream')
        if isinstance(upstream, dict):
            summary['usage']['upstream'] = {k: upstream.get(k) for k in
                                            ('requests', 'usage_known_requests', 'usage_unknown_requests',
                                             'observed_input_tokens', 'observed_output_tokens')}
        if row['status'] == 'needs_review' and evidence is not None:
            review = development.review(home, state, task_id, evidence['candidate_digest'],
                                        reviewer='dot-independent', decision=args.review_decision)
            summary['review'] = {'decision': review['decision'], 'replay_ok': review['replay_ok'],
                                 'receipt': review['receipt']}
            final = dict(state.db.execute('SELECT status,error_code FROM tasks WHERE id=?', (task_id,)).fetchone())
            summary['status_after_review'] = final
            summary['changed_files'] = review['summary']['changed_files']
            summary['commands'] = review['summary']['commands']
        elif row['status'] != 'succeeded':
            summary['blocked_or_failed_result'] = row['result']
        (out / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2))
        print(json.dumps({k: summary[k] for k in summary if k not in ('diff',)},
                         ensure_ascii=False, indent=2))
    finally:
        state.db.close()


if __name__ == '__main__':
    main()
