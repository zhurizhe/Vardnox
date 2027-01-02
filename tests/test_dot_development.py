"""Offline local-layer acceptance for the restricted development executor."""

from contextlib import closing
import difflib
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from test_dot_session import DOT
from vardnox.core.governance import read_config
from vardnox.core.policy import Policy
from vardnox.core.state import State
from vardnox.dot import background, development, management, merge, store
from vardnox.dot.tools import Toolbox
from vardnox.home import initialize

REPO = Path(__file__).resolve().parents[1]
BASELINE_COMMIT = '10d10abc87ea8feb9e7959fa965164b72fe3a672'
FIXED_COMMIT = 'eded4df1bac028077d0af2a4b6bf991bc42101b6'
FILES = ('vardnox/__init__.py', 'vardnox/core/__init__.py',
         'vardnox/core/capabilities.py', 'vardnox/core/publish.py')
WRITE = 'vardnox/core/publish.py'

BLOCK = 1


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _repo_blob(commit, path):
    done = subprocess.run(['git', '-C', str(REPO), 'cat-file', 'blob', f'{commit}:{path}'],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    return done.stdout


def _git(cwd, *args):
    env = {**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1',
           'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.invalid',
           'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid'}
    return subprocess.run(['git', '-C', str(cwd), *args], env=env, check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode().strip()


def make_mirror(root):
    root.mkdir()
    for path in FILES:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_repo_blob(BASELINE_COMMIT, path))
    _git(root, 'init', '-q')
    _git(root, 'add', '-A')
    _git(root, 'commit', '-qm', 'baseline')
    return root, _git(root, 'rev-parse', 'HEAD'), _git(root, 'rev-parse', 'HEAD^{tree}')


def replacements_between(old, new):
    a = old.splitlines(keepends=True)
    b = new.splitlines(keepends=True)
    offsets = [0]
    for line in a:
        offsets.append(offsets[-1] + len(line))
    out = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == 'equal':
            continue
        out.append({'start': offsets[i1], 'end': offsets[i2], 'text': ''.join(b[j1:j2])})
    return out


def make_driver(baseline_text, fixed_text, *, use_test=False):
    def driver(session):
        if use_test:
            session.dispatch('test', {'command_id': 'repro'}, 't-early')
        head = ''.join(baseline_text.splitlines(keepends=True)[:40])
        view = session.dispatch('read', {'file_id': WRITE, 'start': 0, 'end': len(head)}, 'r-1')
        assert view['text'] == head, 'read returns the authorised slice'
        replacements = replacements_between(baseline_text, fixed_text)
        result = session.dispatch('edit', {'file_id': WRITE, 'before_sha256': view['sha256'],
                                           'replacements': replacements}, 'e-1')
        assert result['applied'] is True
        outcome = session.dispatch('test', {'command_id': 'repro'}, 't-1')
        assert outcome['exit'] == 0, outcome
        session.dispatch('report', {'stage': 'edit', 'summary': 'reject unknown bytes rule and enforce byte limit',
                                    'limitations': ['local substitute driver']}, 'p-1')
        return {'done': True}
    return driver


def error_code(exc):
    return getattr(exc, 'code', None) or str(exc)


def effective_code(exc):
    # Idempotent operation replay returns the stored error receipt string when wrapped.
    return getattr(exc, 'code', None) or str(exc)


class DevelopmentBase(unittest.TestCase):
    dev_enabled = True
    confirm = None

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        initialize(self.home)
        self.config_path = self.home / 'config.toml'
        self.rules_dir = self.home / 'approved-dev-rules'
        self.rules_dir.mkdir()
        self.rule_specs = []
        for name in ('CONSTITUTION.md', 'DISPATCH_PROTOCOL.md', 'DEVELOPMENT_CONSTITUTION.md'):
            body = ('Synthetic approved rule: ' + name + '\n').encode()
            (self.rules_dir / name).write_bytes(body)
            self.rule_specs.append({'id': name, 'version': 'fixture-v1', 'sha256': _sha(body)})
        (self.rules_dir / 'manifest.json').write_text(json.dumps(self.rule_specs))
        permissions = 'permissions = ["tasks", "schedules", "development"]'
        if self.confirm is not None:
            permissions += '\nconfirm = ["' + self.confirm + '"]'
        text = DOT.replace('[dot]', '[dot]\n' + permissions)
        if self.dev_enabled:
            text = text.replace('[harness]', '[dot.development]\nenabled = true\nrules_dir = ' + json.dumps(str(self.rules_dir)) + '\n[harness]')
        self.config_path.write_text(text)
        self.state = State(self.home)
        self.db = self.state.db
        self.addCleanup(self.db.close)
        self.owner = store.owner_key(('A1', 'T1', 'U1', 'B1'), 'D1')
        self.mirror, self.commit, self.tree = make_mirror(Path(self.enterContext(tempfile.TemporaryDirectory())) / 'mirror')
        self.repo = development.register_repo(self.home, self.state, 'historical-preflight', self.mirror,
                                              source_commit=BASELINE_COMMIT)
        self.check_bytes = (REPO / 'docs/development-fixtures/preflight_cases.py').read_bytes()
        self.check_digest = development.register_check(self.home, self.state, 'preflight_cases.py', self.check_bytes)
        self.python = os.path.realpath(sys.executable)
        self.baseline_text = _repo_blob(BASELINE_COMMIT, WRITE).decode('utf-8')
        self.fixed_text = _repo_blob(FIXED_COMMIT, WRITE).decode('utf-8')
        self.runner = development.LocalSubstituteRunner(self.home)

    def make_spec(self, **overrides):
        python = os.path.realpath(sys.executable)
        spec = {
            'authorization': {'ref': 'chat-dm:ev-dev', 'branch': '1', 'event_id': 'ev-dev'},
            'repo': {'repo_id': 'historical-preflight', 'commit': self.commit, 'tree': self.tree,
                     'source_commit': BASELINE_COMMIT},
            'goal': 'preflight 识别中文字节限制：正文「汉a」在 3 字节限制下应报告 exceeds_body_max_bytes',
            'expected': '返回 issues: exceeds_body_max_bytes actual=4 limit=3，write_permit 仍为 none',
            'reproduce': '基线在 body_max_bytes=3 时拒绝识别规则（invalid_rules）',
            'preserved': 'max_chars 旧字符规则与标题字节限制保持不变',
            'read_files': list(FILES),
            'write_files': [WRITE],
            'export_files': [WRITE],
            'denied': ['git 历史', '网络', '真实数据', '提交与对外发送', '其他文件'],
            'limits': {'max_files': 1, 'max_patch_bytes': 24576},
            'checks': {'preflight_cases.py': self.check_digest},
            'runtime': {'python': python, 'sha256': _sha(Path(python).read_bytes())},
            'commands': [
                {'id': 'repro', 'cwd': '/src',
                 'argv': ['/runtime/bin/python3', '-I', '-B', '-S', '/checks/preflight_cases.py',
                          'Preflight.test_reproduce'],
                 'baseline': {'exit': 1, 'stdout_contains': ['test_reproduce', 'invalid_rules']},
                 'candidate': {'exit': 0, 'stdout_contains': ['test_reproduce', 'OK']}},
                {'id': 'adjacent', 'cwd': '/src',
                 'argv': ['/runtime/bin/python3', '-I', '-B', '-S', '/checks/preflight_cases.py',
                          'Preflight.test_character_rule_unchanged'],
                 'baseline': {'exit': 0, 'stdout_contains': ['test_character_rule_unchanged', 'OK']},
                 'candidate': {'exit': 0, 'stdout_contains': ['test_character_rule_unchanged', 'OK']}},
                {'id': 'target', 'cwd': '/src',
                 'argv': ['/runtime/bin/python3', '-I', '-B', '-S', '/checks/preflight_cases.py'],
                 'baseline': {'exit': 1, 'stdout_contains': ['FAILED']},
                 'candidate': {'exit': 0, 'stdout_contains': ['Ran 5 tests', 'OK']}},
            ],
            'sandbox': {'cpu': 1, 'memory_mb': 512, 'pids': 32, 'disk_mb': 32,
                        'output_bytes': 65536, 'wall_seconds': 600, 'per_command_seconds': 10},
            'budget': {'priority': 'normal', 'not_before': 0, 'deadline': int(time.time()) + 900,
                       'model_turns': 2, 'requests': 8, 'tokens': 64000, 'cost_limit': 0},
            'rules': [dict(item) for item in self.rule_specs],
            'routes': [],
            'reviewer': 'dot-independent',
        }
        spec.update(overrides)
        return spec

    def request(self, text='授权开发修复', event_id='ev-dev', owner=None, scope='main'):
        ident = store.ingest(self.home, self.state, owner or self.owner, scope, event_id, text, thread_ts='1.1')
        self.db.execute("UPDATE dot_inbox SET status='running' WHERE id=?", (ident,))
        row = self.db.execute('SELECT * FROM dot_inbox WHERE id=?', (ident,)).fetchone()
        box = Toolbox(self.home, self.state, owner or self.owner, scope, inbox_id=ident, branch=row['branch'])
        return row, box

    def prepare(self, **overrides):
        row, box = self.request()
        spec = self.make_spec(**overrides)
        card = development.prepare_card(self.home, self.state, self.owner, 'main', spec)
        return box, card

    def submit(self, box, card):
        out = box.dispatch('vardnox_development_submit',
                           {'spec_ref': card['spec_ref'], 'spec_digest': card['spec_digest']}, 'call-1')
        return out

    def run_task(self, driver):
        with patch.object(development, 'make_runner', return_value=self.runner), \
                patch.object(development, 'make_driver', side_effect=lambda *a, **k: driver):
            return background.process_one(self.home, self.state)

    def task(self, ident):
        return dict(self.db.execute('SELECT * FROM tasks WHERE id=?', (ident,)).fetchone())

    def latest_run(self, task_id):
        return dict(self.db.execute('SELECT * FROM dot_runs WHERE task_id=? ORDER BY id DESC LIMIT 1', (task_id,)).fetchone())


class FullFlowTests(DevelopmentBase):
    def test_card_reaches_review_then_accepts_with_single_receipt(self):
        box, card = self.prepare()
        submitted = self.submit(box, card)
        task_id = submitted['after']['id']
        self.assertEqual(submitted['after']['queue_role'], 'development')
        self.assertEqual(submitted['after']['execution_mode'], 'development')
        self.assertEqual(self.task(task_id)['status'], 'queued')
        head_before = _git(self.mirror, 'rev-parse', 'HEAD')
        branches_before = _git(self.mirror, 'branch', '--list')

        driver = make_driver(self.baseline_text, self.fixed_text, use_test=True)
        self.assertEqual(self.run_task(driver), task_id)
        row = self.task(task_id)
        self.assertEqual(row['status'], 'needs_review')
        self.assertEqual(row['error_code'], 'candidate_ready')
        # Sealing is not success and creates no commit on the mirror or workspace.
        self.assertEqual(_git(self.mirror, 'rev-parse', 'HEAD'), head_before)
        evidence = self.db.execute('SELECT * FROM dot_dev_evidence WHERE task_id=?', (task_id,)).fetchone()
        self.assertIsNotNone(evidence)
        digest = evidence['candidate_digest']
        ws = self.db.execute('SELECT * FROM dot_dev_workspaces WHERE task_id=?', (task_id,)).fetchone()
        self.assertEqual(ws['status'], 'sealed')
        self.assertEqual(_git(ws['path'], 'rev-parse', 'HEAD'), self.commit)
        self.assertNotEqual((Path(ws['path']) / WRITE).read_bytes(), self.baseline_text.encode('utf-8'))

        preview = development.review(self.home, self.state, task_id, digest,
                                     reviewer='dot-independent', runner=self.runner)
        self.assertEqual(preview['decision'], 'pending')
        self.assertTrue(preview['replay_ok'])
        self.assertEqual(self.task(task_id)['status'], 'needs_review')
        self.assertEqual(self.db.execute('SELECT count(*) FROM dot_dev_reviews WHERE task_id=?', (task_id,)).fetchone()[0], 0)
        result = development.review(self.home, self.state, task_id, digest,
                                    reviewer='dot-independent', decision='accepted', runner=self.runner)
        self.assertEqual(result['decision'], 'accepted')
        self.assertTrue(result['replay_ok'])
        final = self.task(task_id)
        self.assertEqual(final['status'], 'succeeded')
        self.assertIn('dot-independent', result['receipt'])
        self.assertIn('未执行', result['receipt'])
        again = development.review(self.home, self.state, task_id, digest,
                                   reviewer='dot-independent', runner=self.runner)
        self.assertTrue(again['duplicate'])
        rows = self.db.execute("SELECT count(*) FROM deliveries WHERE task_id=? AND event_id=?",
                               (task_id, f'dot-job:{task_id}:review')).fetchone()[0]
        self.assertEqual(rows, 1)
        reviews = self.db.execute('SELECT decision FROM dot_dev_reviews WHERE task_id=?', (task_id,)).fetchall()
        self.assertEqual([r[0] for r in reviews], ['accepted'])
        # User-facing task detail exposes definitions, evidence and decisions.
        detail = Toolbox(self.home, self.state, self.owner, 'main').task_detail(task_id)
        self.assertEqual(detail['development']['reviews'][0]['decision'], 'accepted')
        self.assertEqual(detail['development']['definitions'][0]['repo_id'], 'historical-preflight')

    def test_production_make_driver_returns_callable_for_the_run(self):
        sentinel = object()
        calls = []
        with patch.object(development, 'native_dev_driver', side_effect=lambda *a: calls.append(a) or sentinel):
            driver = development.make_driver(self.home, self.state, {}, None, None, {}, 7)
            self.assertTrue(callable(driver))
            self.assertIs(driver('session'), sentinel)
        self.assertEqual(len(calls), 1)

    def test_missing_isolation_blocks_without_edits(self):
        box, card = self.prepare()
        task_id = self.submit(box, card)['after']['id']
        # No runner patch: the production path refuses without Linux isolation.
        background.process_one(self.home, self.state)
        row = self.task(task_id)
        self.assertEqual(row['status'], 'blocked')
        self.assertEqual(json.loads(row['result'])['reason'], 'isolation_unavailable')
        ws = self.db.execute('SELECT * FROM dot_dev_workspaces WHERE task_id=?', (task_id,)).fetchone()
        self.assertEqual(ws['status'], 'reserved')
        self.assertFalse(Path(ws['path']).exists())
        self.assertEqual(self.db.execute('SELECT count(*) FROM dot_dev_evidence').fetchone()[0], 0)

    def test_baseline_mismatch_blocks_before_edit(self):
        box, card = self.prepare(commands=[
            {'id': 'repro', 'cwd': '/src',
             'argv': ['/runtime/bin/python3', '-I', '-B', '-S', '/checks/preflight_cases.py',
                      'Preflight.test_character_rule_unchanged'],
             'baseline': {'exit': 1, 'stdout_contains': ['test_character_rule_unchanged']},
             'candidate': {'exit': 0, 'stdout_contains': ['OK']}},
        ])
        task_id = self.submit(box, card)['after']['id']
        called = []
        self.run_task(lambda session: called.append(1))
        row = self.task(task_id)
        self.assertEqual(row['status'], 'blocked')
        self.assertEqual(json.loads(row['result'])['reason'], 'reproduce_mismatch')
        self.assertEqual(called, [])
        # No model attempt was reserved and no edit intent was written.
        self.assertEqual(self.db.execute('SELECT count(*) FROM call_attempts WHERE task_id=?', (task_id,)).fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM dot_effects').fetchone()[0], 0)

    def test_edit_scope_stale_content_and_extra_file_are_refused(self):
        box, card = self.prepare()
        task_id = self.submit(box, card)['after']['id']

        def bad_driver(session):
            view = session.dispatch('read', {'file_id': WRITE}, 'r-1')
            for args, code in (
                ({'file_id': 'vardnox/core/capabilities.py', 'before_sha256': view['sha256'],
                  'replacements': [{'start': 0, 'end': 0, 'text': 'x'}]}, 'file_not_writable'),
                ({'file_id': WRITE, 'before_sha256': '0' * 64,
                  'replacements': [{'start': 0, 'end': 1, 'text': 'x'}]}, 'stale_content'),
                ({'file_id': '/etc/passwd', 'before_sha256': view['sha256'],
                  'replacements': [{'start': 0, 'end': 0, 'text': 'x'}]}, 'file_not_writable'),
                ({'file_id': WRITE, 'before_sha256': view['sha256'],
                  'replacements': [{'start': 0, 'end': 30, 'text': 'x'},
                                   {'start': 10, 'end': 12, 'text': 'y'}]}, 'overlapping_ranges'),
            ):
                with self.assertRaises(development.DevError) as caught:
                    session.dispatch('edit', args, 'e-bad')
                self.assertEqual(caught.exception.code, code)
            with self.assertRaises(development.DevError) as caught:
                session.dispatch('vardnox_task_update', {'id': task_id, 'version': 1, 'action': 'cancel'}, 'm-1')
            self.assertEqual(caught.exception.code, 'unknown_tool')
            with self.assertRaises(development.DevError):
                session.dispatch('test', {'command_id': 'arbitrary'}, 't-bad')
            assert 'x' not in view['text'] or True
            session.dispatch('report', {'stage': 'edit', 'summary': 'no change', 'limitations': []}, 'p-1')

        self.run_task(bad_driver)
        row = self.task(task_id)
        # Nothing changed: the unchanged baseline still fails repro, never reported as success.
        self.assertEqual(row['status'], 'failed')
        self.assertEqual(row['error_code'], 'tests_failed')
        ws = self.db.execute('SELECT * FROM dot_dev_workspaces WHERE task_id=?', (task_id,)).fetchone()
        content = (Path(ws['path']) / WRITE).read_bytes()
        self.assertEqual(_sha(content), _sha(self.baseline_text.encode('utf-8')))

    def test_parent_symlink_is_rejected_before_read_or_edit(self):
        box, card = self.prepare()
        task_id = self.submit(box, card)['after']['id']
        external = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'outside'
        external.mkdir()
        sentinel = external / 'publish.py'
        sentinel.write_text('external canary')
        rejected = []
        def driver(session):
            core = Path(session.workspace['path']) / 'vardnox/core'
            moved = core.with_name('core-original')
            core.rename(moved)
            core.symlink_to(external, target_is_directory=True)
            try:
                try:
                    session.dispatch('read', {'file_id': WRITE}, 'symlink-read')
                except development.DevError:
                    rejected.append('read')
                try:
                    session.dispatch('edit', {'file_id': WRITE, 'before_sha256': _sha(b'external canary'),
                                   'replacements': [{'start': 0, 'end': 1, 'text': 'X'}]}, 'symlink-edit')
                except development.DevError:
                    rejected.append('edit')
            finally:
                core.unlink()
                moved.rename(core)
        self.run_task(driver)
        self.assertEqual(rejected, ['read', 'edit'])
        self.assertEqual(sentinel.read_text(), 'external canary')
        self.assertEqual(self.task(task_id)['status'], 'failed')
        self.assertEqual(self.db.execute('SELECT count(*) FROM dot_dev_evidence WHERE task_id=?', (task_id,)).fetchone()[0], 0)

    def test_existing_intended_effect_cannot_write_again(self):
        box, card = self.prepare()
        task_id = self.submit(box, card)['after']['id']
        def driver(session):
            raw = self.baseline_text.encode()
            new = ('#' + self.baseline_text).encode()
            intent = development._canonical({'file': WRITE, 'before': _sha(raw), 'after': _sha(new)}).decode()
            key = f'dev:{task_id}:1:edit:1'
            session.manager.begin_effect(session.ctx.run, key, _sha(intent.encode()), intent)
            session.dispatch('edit', {'file_id': WRITE, 'before_sha256': _sha(raw),
                           'replacements': [{'start': 0, 'end': 0, 'text': '#'}]}, 'edit-replay')
        self.run_task(driver)
        ws = self.db.execute('SELECT * FROM dot_dev_workspaces WHERE task_id=?', (task_id,)).fetchone()
        self.assertEqual((Path(ws['path']) / WRITE).read_bytes(), self.baseline_text.encode())
        self.assertEqual(self.task(task_id)['status'], 'needs_review')
        self.assertEqual(ws['status'], 'isolated')
        self.assertEqual(self.db.execute('SELECT status FROM dot_effects WHERE task_id=?', (task_id,)).fetchone()[0], 'intended')

    def test_edit_accepts_unique_old_new_replacement(self):
        box, card = self.prepare()
        task_id = self.submit(box, card)['after']['id']
        baseline = self.baseline_text
        target = 'known_keys = {"platform", "version", "required_fields", "max_chars", "max_media",'
        fixed = baseline.replace(
            '                  "body_max_chars", "required_media"}',
            '                  "body_max_chars", "body_max_bytes", "title_max_bytes", "required_media"}', 1)

        def old_new_driver(session):
            view = session.dispatch('read', {'file_id': WRITE}, 'r-1')
            with self.assertRaises(development.DevError) as caught:
                session.dispatch('edit', {'file_id': WRITE, 'before_sha256': view['sha256'],
                                          'replacements': [{'old': 'publish.preflight@1', 'new': 'x'}]}, 'e-dup')
            self.assertIn(caught.exception.code, ('old_text_not_unique', 'old_text_missing'))
            with self.assertRaises(development.DevError) as caught:
                session.dispatch('edit', {'file_id': WRITE, 'before_sha256': view['sha256'],
                                          'replacements': [{'old': 'no such marker', 'new': 'x'}]}, 'e-missing')
            self.assertEqual(caught.exception.code, 'old_text_missing')
            applied = session.dispatch('edit', {
                'file_id': WRITE, 'before_sha256': view['sha256'],
                'replacements': [{
                    'old': '                  "body_max_chars", "required_media"}',
                    'new': '                  "body_max_chars", "body_max_bytes", "title_max_bytes", "required_media"}'}]}, 'e-1')
            self.assertTrue(applied['applied'])
            session.dispatch('report', {'stage': 'edit', 'summary': 'rule key', 'limitations': []}, 'p-1')

        self.run_task(old_new_driver)
        row = self.task(task_id)
        self.assertEqual(row['status'], 'failed')
        self.assertEqual(row['error_code'], 'tests_failed')
        ws = self.db.execute('SELECT path FROM dot_dev_workspaces WHERE task_id=?', (task_id,)).fetchone()
        self.assertIn('body_max_bytes', (Path(ws[0]) / WRITE).read_text(encoding='utf-8'))

    def test_unexpected_file_and_out_of_scope_fail_seal(self):
        box, card = self.prepare()
        task_id = self.submit(box, card)['after']['id']

        def sneaky(session):
            ws = Path(session.workspace['path'])
            (ws / 'vardnox/core/extra.py').write_text('x = 1\n')
            session.dispatch('report', {'stage': 'edit', 'summary': 'wrote extra', 'limitations': []}, 'p-1')

        self.run_task(sneaky)
        row = self.task(task_id)
        self.assertEqual(row['status'], 'failed')
        self.assertIn(row['error_code'], ('unexpected_file', 'empty_change', 'edit_failed'))
        self.assertEqual(self.db.execute('SELECT count(*) FROM dot_dev_evidence WHERE task_id=?',
                                         (task_id,)).fetchone()[0], 0)

    def test_review_rejects_mismatch_and_tampered_evidence(self):
        box, card = self.prepare()
        task_id = self.submit(box, card)['after']['id']
        self.run_task(make_driver(self.baseline_text, self.fixed_text))
        digest = self.db.execute('SELECT candidate_digest FROM dot_dev_evidence WHERE task_id=?',
                                 (task_id,)).fetchone()[0]
        # Wrong reviewer identity cannot decide.
        with self.assertRaises(development.DevError) as caught:
            development.review(self.home, self.state, task_id, digest, reviewer='executor-self',
                               runner=self.runner)
        self.assertEqual(caught.exception.code, 'reviewer_mismatch')
        # Altered evidence no longer matches the sealed candidate digest.
        self.db.execute("UPDATE dot_dev_evidence SET diff=diff || ' ' WHERE task_id=?", (task_id,))
        with self.assertRaises(development.DevError) as caught:
            development.review(self.home, self.state, task_id, digest, reviewer='dot-independent',
                               runner=self.runner)
        self.assertEqual(caught.exception.code, 'evidence_mismatch')
        self.assertEqual(self.task(task_id)['status'], 'needs_review')

    def test_explicit_rejection_marks_failed_without_restart(self):
        box, card = self.prepare()
        task_id = self.submit(box, card)['after']['id']
        self.run_task(make_driver(self.baseline_text, self.fixed_text))
        digest = self.db.execute('SELECT candidate_digest FROM dot_dev_evidence WHERE task_id=?',
                                 (task_id,)).fetchone()[0]
        result = development.review(self.home, self.state, task_id, digest,
                                    reviewer='dot-independent', decision='rejected', runner=self.runner)
        self.assertEqual(result['decision'], 'rejected')
        row = self.task(task_id)
        self.assertEqual(row['status'], 'failed')
        self.assertEqual(row['error_code'], 'reviewer_rejected')
        # Re-delivering the same rejected candidate is idempotent and terminal.
        again = development.review(self.home, self.state, task_id, digest,
                                   reviewer='dot-independent', runner=self.runner)
        self.assertTrue(again['duplicate'])
        self.assertEqual(again['decision'], 'rejected')
        self.assertEqual(self.task(task_id)['status'], 'failed')
        manager = management.Management(self.home, self.state)
        try:
            self.assertIsNone(manager.claim(read_config(self.home)))
        finally:
            manager.close()


class CardAndApprovalTests(DevelopmentBase):
    def test_card_submission_binds_owner_scope_branch_event_digest_and_single_use(self):
        row, box = self.request()
        card = development.prepare_card(self.home, self.state, self.owner, 'main', self.make_spec())
        # Wrong digest.
        with self.assertRaises(ValueError) as caught:
            box.dispatch('vardnox_development_submit',
                         {'spec_ref': card['spec_ref'], 'spec_digest': 'b' * 64}, 'c1')
        self.assertEqual(caught.exception.code, 'card_digest_mismatch')
        # Another conversation scope cannot use this card.
        stranger = Toolbox(self.home, self.state, self.owner, 'thread:other')
        self.assertEqual(stranger.tasks(id=1)['tasks'], [])
        # A stranger without the required permission is refused by the intake gate first.
        unauthorised = store.owner_key(('A2', 'T1', 'U2', 'B1'), 'D2')
        with self.assertRaises(ValueError) as caught:
            Toolbox(self.home, self.state, unauthorised, 'main').dispatch(
                'vardnox_development_submit',
                {'spec_ref': card['spec_ref'], 'spec_digest': card['spec_digest']}, 'c2')
        self.assertEqual(str(caught.exception), 'unauthorised')
        # A different source event in the same scope does not match the authorisation.
        later, later_box = self.request('后来的一句', event_id='ev-late')
        with self.assertRaises(ValueError) as caught:
            later_box.dispatch('vardnox_development_submit',
                               {'spec_ref': card['spec_ref'], 'spec_digest': card['spec_digest']}, 'c3')
        self.assertEqual(caught.exception.code, 'authorization_mismatch')
        # The exact original request consumes the card once.
        ok = box.dispatch('vardnox_development_submit',
                          {'spec_ref': card['spec_ref'], 'spec_digest': card['spec_digest']}, 'c4')
        self.assertEqual(ok['after']['status'], 'queued')
        self.assertEqual(self.db.execute('SELECT count(*) FROM tasks WHERE queue_role=?', ('development',)).fetchone()[0], 1)
        # Any second consumption path (bypassing operation de-duplication) is refused too.
        request_row = dict(self.db.execute('SELECT * FROM dot_inbox WHERE id=?', (row['id'],)).fetchone())
        with self.assertRaises(development.DevError) as caught:
            with self.state.write_transaction():
                development.submit_card(self.state, self.home, request_row,
                                        {'spec_ref': card['spec_ref'], 'spec_digest': card['spec_digest']},
                                        time.time())
        self.assertEqual(caught.exception.code, 'card_already_consumed')

    def test_expired_card_is_refused_and_marked(self):
        row, box = self.request()
        card = development.prepare_card(self.home, self.state, self.owner, 'main', self.make_spec(),
                                        now=time.time() - 7200, expires=3600)
        with self.assertRaises(ValueError) as caught:
            box.dispatch('vardnox_development_submit',
                         {'spec_ref': card['spec_ref'], 'spec_digest': card['spec_digest']}, 'c1')
        self.assertEqual(caught.exception.code, 'card_expired')
        self.assertEqual(self.db.execute('SELECT count(*) FROM tasks').fetchone()[0], 0)
        # A direct second attempt with the expired card is still refused.
        request_row = dict(self.db.execute('SELECT * FROM dot_inbox WHERE id=?', (row['id'],)).fetchone())
        with self.assertRaises(development.DevError) as caught:
            with self.state.write_transaction():
                development.submit_card(self.state, self.home, request_row,
                                        {'spec_ref': card['spec_ref'], 'spec_digest': card['spec_digest']},
                                        time.time() + 1)
        self.assertEqual(caught.exception.code, 'card_expired')
        self.assertEqual(self.db.execute('SELECT count(*) FROM tasks').fetchone()[0], 0)

    def test_invalid_cards_are_rejected_before_storage(self):
        row, box = self.request()
        bad_overrides = [
            {'write_files': ['vardnox/core/not_there.py']},
            {'write_files': ['vardnox/core/capabilities.py'], 'read_files': list(FILES),
             'limits': {'max_files': 99, 'max_patch_bytes': 10}},
            {'budget': {'priority': 'normal', 'not_before': 0, 'deadline': int(time.time()) + 100,
                        'model_turns': 2, 'requests': 8, 'tokens': 64000, 'cost_limit': 5}},
            {'repo': {'repo_id': 'historical-preflight', 'commit': self.commit, 'tree': 'c' * 40,
                      'source_commit': BASELINE_COMMIT}},
            {'commands': [{'id': 'repro', 'cwd': '/src', 'argv': ['/runtime/bin/python3', '-c', 'import os'],
                           'baseline': {'exit': 1}, 'candidate': {'exit': 0}}]},
            {'runtime': {'python': os.path.realpath(sys.executable), 'sha256': 'd' * 64}},
        ]
        for override in bad_overrides:
            with self.subTest(override=list(override)):
                with self.assertRaises(development.DevError):
                    development.prepare_card(self.home, self.state, self.owner, 'main',
                                             self.make_spec(**override))
        self.assertEqual(self.db.execute('SELECT count(*) FROM dot_dev_cards').fetchone()[0], 0)


class RuleBindingTests(DevelopmentBase):
    def test_drift_before_prepare_blocks_card(self):
        (self.rules_dir / 'CONSTITUTION.md').write_text('replaced')
        with self.assertRaises(development.DevError) as caught:
            self.prepare()
        self.assertEqual(caught.exception.code, 'policy_drift')
        self.assertEqual(self.db.execute('SELECT count(*) FROM dot_dev_cards').fetchone()[0], 0)

    def test_drift_after_submission_blocks_before_model(self):
        box, card = self.prepare()
        task_id = self.submit(box, card)['after']['id']
        (self.rules_dir / 'DISPATCH_PROTOCOL.md').unlink()
        called = []
        self.run_task(lambda session: called.append(1))
        self.assertEqual(called, [])
        self.assertEqual(self.task(task_id)['status'], 'blocked')
        self.assertEqual(json.loads(self.task(task_id)['result'])['reason'], 'policy_drift')
        self.assertEqual(self.db.execute('SELECT count(*) FROM call_attempts WHERE task_id=?', (task_id,)).fetchone()[0], 0)

    def test_drift_during_run_and_before_review_blocks_acceptance(self):
        box, card = self.prepare()
        task_id = self.submit(box, card)['after']['id']
        path = self.rules_dir / 'DEVELOPMENT_CONSTITUTION.md'
        original = path.read_bytes()
        def driver(session):
            path.write_text('drift')
            with self.assertRaises(development.DevError) as caught:
                session.dispatch('read', {'file_id': WRITE}, 'after-drift')
            self.assertEqual(caught.exception.code, 'policy_drift')
        self.run_task(driver)
        self.assertNotEqual(self.task(task_id)['status'], 'succeeded')
        self.assertEqual(self.db.execute('SELECT count(*) FROM dot_dev_evidence WHERE task_id=?', (task_id,)).fetchone()[0], 0)
        path.write_bytes(original)
        row, box = self.request(event_id='ev-dev-review')
        spec = self.make_spec(authorization={'ref': 'chat-dm:ev-dev-review', 'branch': str(row['branch']), 'event_id': 'ev-dev-review'})
        card = development.prepare_card(self.home, self.state, self.owner, 'main', spec)
        task_id = self.submit(box, card)['after']['id']
        self.run_task(make_driver(self.baseline_text, self.fixed_text))
        digest = self.db.execute('SELECT candidate_digest FROM dot_dev_evidence WHERE task_id=?', (task_id,)).fetchone()[0]
        path.write_text('drift again')
        with self.assertRaises(development.DevError) as caught:
            development.review(self.home, self.state, task_id, digest, reviewer='dot-independent', runner=self.runner)
        self.assertEqual(caught.exception.code, 'policy_drift')
        self.assertEqual(self.task(task_id)['status'], 'needs_review')


class ApprovalFlowTests(DevelopmentBase):
    confirm = 'development'

    def _send_all(self):
        rows = self.db.execute("SELECT id FROM deliveries WHERE state='pending'").fetchall()
        for row in rows:
            self.db.execute("UPDATE deliveries SET state='sent', remote_ts='local-'||id WHERE id=?", (row['id'],))

    def decide(self, key, *, send=True):
        if send:
            self._send_all()
        incoming = store.ingest(self.home, self.state, self.owner, 'main',
                                'ev-approve-' + str(time.time_ns()), f'批准操作 #{key}', thread_ts='1.1')
        return self.db.execute('SELECT response FROM dot_inbox WHERE id=?', (incoming,)).fetchone()[0]

    def pending(self):
        row, box = self.request()
        card = development.prepare_card(self.home, self.state, self.owner, 'main', self.make_spec())
        key = 'call-%d' % (len(card['spec_ref']) + time.time_ns())
        result = box.dispatch('vardnox_development_submit',
                              {'spec_ref': card['spec_ref'], 'spec_digest': card['spec_digest']}, key)
        self.assertEqual(result['status'], 'pending_approval')
        self.assertEqual(self.db.execute('SELECT count(*) FROM tasks').fetchone()[0], 0)
        return result

    def test_unsent_or_truncated_card_preview_blocks_approval(self):
        pending = self.pending()
        key = pending['approval_id']
        preview = self.db.execute("""SELECT d.* FROM dot_approvals a JOIN deliveries d ON d.id=a.preview_delivery
            WHERE a.id=?""", (key,)).fetchone()
        self.assertEqual(preview['display_kind'], 'full')
        self.assertIn('禁止：', preview['payload'])
        self.assertIn('可送模：', preview['payload'])
        self.assertIn(WRITE, preview['payload'])
        # Preview still pending (never shown to the user): approval is refused.
        reply = self.decide(key, send=False)
        self.assertIn('未执行', reply)
        self.assertEqual(self.db.execute('SELECT count(*) FROM tasks').fetchone()[0], 0)
        # A truncated preview is invalidated even if both messages are marked sent.
        key2 = self.pending()['approval_id']
        self.db.execute("UPDATE deliveries SET payload='卡片已截短', display_kind='partial' WHERE id="
                        "(SELECT preview_delivery FROM dot_approvals WHERE id=?)", (key2,))
        reply = self.decide(key2)
        self.assertIn('未执行', reply)
        self.assertEqual(self.db.execute('SELECT count(*) FROM tasks').fetchone()[0], 0)

    def test_approved_submission_creates_exactly_one_task(self):
        key = self.pending()['approval_id']
        reply = self.decide(key)
        self.assertIn('已执行', reply)
        self.assertEqual(self.db.execute('SELECT count(*) FROM tasks WHERE queue_role=?', ('development',)).fetchone()[0], 1)
        again = self.decide(key)
        self.assertEqual(self.db.execute('SELECT count(*) FROM tasks WHERE queue_role=?', ('development',)).fetchone()[0], 1)


class RoleBoundaryTests(DevelopmentBase):
    def test_development_entry_off_by_default_and_permission_required(self):
        # Disabled switch: same card cannot be submitted because permission gate fails first.
        row, box = self.request()
        card = development.prepare_card(self.home, self.state, self.owner, 'main', self.make_spec())
        text = self.config_path.read_text()
        self.config_path.write_text(text.replace('permissions = ["tasks", "schedules", "development"]',
                                                 'permissions = ["tasks", "schedules"]'))
        with self.assertRaises(ValueError) as caught:
            box.dispatch('vardnox_development_submit',
                         {'spec_ref': card['spec_ref'], 'spec_digest': card['spec_digest']}, 'c1')
        self.assertEqual(error_code(caught.exception), 'permission_changed')
        self.config_path.write_text(text)
        submitted = box.dispatch('vardnox_development_submit',
                                 {'spec_ref': card['spec_ref'], 'spec_digest': card['spec_digest']}, 'c2')
        task_id = submitted['after']['id']
        # Switch off after enqueue: task stays queued, never claimed.
        self.config_path.write_text(text.replace('[dot.development]\nenabled = true\n', '[dot.development]\nenabled = false\n'))
        manager = management.Management(self.home, self.state)
        try:
            self.assertIsNone(manager.claim(read_config(self.home)))
        finally:
            manager.close()
        self.assertEqual(self.task(task_id)['status'], 'queued')

    def test_role_queues_arbitrate_with_independent_gates(self):
        row, box = self.request()
        card = development.prepare_card(self.home, self.state, self.owner, 'main', self.make_spec())
        task_id = box.dispatch('vardnox_development_submit',
                               {'spec_ref': card['spec_ref'], 'spec_digest': card['spec_digest']}, 'c1')['after']['id']
        # A research task queued with higher priority is chosen first.
        research = box.dispatch('vardnox_task_submit', {'task': 'collect facts', 'priority': 'high'}, 'c2')['after']['id']
        manager = management.Management(self.home, self.state)
        try:
            claimed = manager.claim(read_config(self.home))
            self.assertEqual(claimed['job']['id'], research)
            self.assertEqual(claimed['job']['queue_role'], 'research')
        finally:
            manager.close()
        # Release the research claim and block the research gate; development must still be claimable.
        self.db.execute("UPDATE tasks SET status='queued',started=NULL WHERE id=?", (research,))
        self.db.execute("UPDATE dot_runs SET status='released',lease_until=NULL,closed=1 WHERE task_id=?", (research,))
        self.db.execute("UPDATE dot_job_runs SET stage='finished',closed=1 WHERE task_id=?", (research,))
        self.db.execute("UPDATE policy_state SET pause_reason='consecutive_failures' WHERE id=1")
        manager = management.Management(self.home, self.state)
        try:
            claimed = manager.claim(read_config(self.home))
            self.assertEqual(claimed['job']['id'], task_id)
            self.assertEqual(claimed['job']['queue_role'], 'development')
        finally:
            manager.close()
        self.db.execute("UPDATE policy_state SET pause_reason=NULL WHERE id=1")

    def test_development_failures_do_not_touch_research_gate(self):
        self.db.execute("UPDATE dev_policy_state SET failure_count=0 WHERE id=1")
        Policy(self.db, 'development').finished(999, None, 'failed', 'tests_failed', time.time())
        self.assertEqual(Policy(self.db, 'development').row()['failure_count'], 1)
        self.assertEqual(Policy(self.db, 'research').row()['failure_count'], 0)
        self.assertEqual(Policy(self.db, 'chat').row()['failure_count'], 0)

    def test_other_owner_cannot_read_development_task(self):
        row, box = self.request()
        card = development.prepare_card(self.home, self.state, self.owner, 'main', self.make_spec())
        task_id = box.dispatch('vardnox_development_submit',
                               {'spec_ref': card['spec_ref'], 'spec_digest': card['spec_digest']}, 'c1')['after']['id']
        other_box = Toolbox(self.home, self.state, self.owner, 'thread:other')
        self.assertEqual(other_box.tasks(id=task_id)['tasks'], [])
        with self.assertRaises(ValueError) as caught:
            other_box.usage(task_id=task_id)
        self.assertEqual(str(caught.exception), 'object_not_visible')
        stranger = store.owner_key(('A2', 'T1', 'U2', 'B1'), 'D2')
        with self.assertRaises(ValueError) as caught:
            Toolbox(self.home, self.state, stranger, 'main').dispatch(
                'vardnox_tasks', {'id': task_id}, 'c-other')
        self.assertEqual(str(caught.exception), 'unauthorised')

    def test_workspace_row_is_exclusive_and_repo_mismatch_refuses(self):
        row, box = self.request()
        card = development.prepare_card(self.home, self.state, self.owner, 'main', self.make_spec())
        box.dispatch('vardnox_development_submit',
                     {'spec_ref': card['spec_ref'], 'spec_digest': card['spec_digest']}, 'c1')
        workspace_id = card['card']['workspace']['workspace_id']
        self.db.execute("""UPDATE dot_dev_workspaces SET branch='dev/taken' WHERE workspace_id=?""", (workspace_id,))
        card2 = development.prepare_card(self.home, self.state, self.owner, 'main', self.make_spec(
            repo={'repo_id': 'historical-preflight', 'commit': self.commit, 'tree': self.tree,
                  'source_commit': BASELINE_COMMIT}))
        with self.assertRaises(development.DevError) as caught:
            development.register_repo(self.home, self.state, 'historical-preflight', self.mirror)
            self.db.execute("UPDATE dot_dev_repos SET commit_sha=? WHERE repo_id='historical-preflight'", ('e' * 40,))
            development.submit_card(self.state, self.home,
                                    dict(self.db.execute('SELECT * FROM dot_inbox WHERE id=?', (row['id'],)).fetchone()),
                                    {'spec_ref': card2['spec_ref'], 'spec_digest': card2['spec_digest']},
                                    time.time())
        self.assertEqual(caught.exception.code, 'repo_mismatch')
        self.assertEqual(self.db.execute('SELECT count(*) FROM tasks WHERE queue_role=?', ('development',)).fetchone()[0], 1)


class GatewayTests(DevelopmentBase):
    def card(self):
        return development.prepare_card(self.home, self.state, self.owner, 'main', self.make_spec())['card']

    def test_routes_require_registered_free_proof(self):
        card = self.card()
        with self.assertRaises(development.DevError) as caught:
            development.check_routes(card, time.time())
        self.assertEqual(caught.exception.code, 'route_unapproved')
        route = {'id': 'scnet', 'model': 'scnet-max', 'base_url': 'https://example.invalid/v1', 'billing': 'free',
                 'proof_digest': 'f' * 64, 'proof_expires': int(time.time()) + 60}
        card['routes'] = [dict(route)]
        self.assertEqual(development.check_routes(card, time.time())['model'], 'scnet-max')
        card['routes'] = [dict(route, proof_expires=int(time.time()) - 1)]
        with self.assertRaises(development.DevError) as caught:
            development.check_routes(card, time.time())
        self.assertEqual(caught.exception.code, 'route_proof_expired')

    def test_route_proof_binds_endpoint_and_expires(self):
        card = self.card()
        route = {'id': 'approved', 'model': 'model-a', 'base_url': 'https://example.invalid/v1',
                 'billing': 'free', 'proof_digest': 'f' * 64, 'proof_expires': int(time.time()) + 60}
        card['routes'] = [route]
        (self.rules_dir / 'route-proofs.json').write_text(json.dumps([route]))
        matching = {'model': 'model-a', 'base_url': route['base_url'], 'billing': 'free'}
        self.assertEqual(development.check_routes(card, time.time(), home=self.home, routing=matching), route)
        with self.assertRaises(development.DevError) as caught:
            development.check_routes(card, time.time(), home=self.home,
                                     routing=dict(matching, base_url='https://other.invalid/v1'))
        self.assertEqual(caught.exception.code, 'route_unapproved')
        (self.rules_dir / 'route-proofs.json').write_text('[]')
        with self.assertRaises(development.DevError):
            development.check_routes(card, time.time(), home=self.home, routing=matching)

    def test_loopback_free_gateway_requires_exact_approved_registration(self):
        route = {'id': 'approved', 'model': 'model-a', 'base_url': 'http://127.0.0.1:17832/v1',
                 'billing': 'free', 'proof_digest': 'f' * 64, 'proof_expires': int(time.time()) + 60}
        card = self.card()
        card['routes'] = [route]
        development.validate_card(card)
        (self.rules_dir / 'route-proofs.json').write_text(json.dumps([route]))
        routing = {k: route[k] for k in ('model', 'base_url', 'billing')}
        self.assertEqual(development.check_routes(card, time.time(), home=self.home, routing=routing), route)
        for url in ('http://192.0.2.1/v1', 'http://example.invalid/v1',
                    'http://user:pass@127.0.0.1:17832/v1', 'http://127.0.0.1:17832/v1?x=1'):
            with self.subTest(url=url):
                card['routes'] = [dict(route, base_url=url)]
                with self.assertRaises(development.DevError):
                    development.validate_card(card)
        card['routes'] = [dict(route, base_url='http://127.0.0.1:17833/v1')]
        with self.assertRaises(development.DevError):
            development.check_routes(card, time.time(), home=self.home, routing=routing)

    def test_development_selects_dedicated_free_route_without_mutating_chat(self):
        from vardnox.dot import native
        from vardnox.core.governance import read_config
        original = read_config(self.home)
        original['dot'].update(model='chat-model', base_url='http://127.0.0.1:17832/v1', billing='local')
        route = {'model': 'SCNet-Max', 'base_url': 'http://127.0.0.1:17833/v1', 'billing': 'free'}
        original['dot']['development']['route'] = route
        self.assertEqual(native.route(development.model_config(original)), route)
        self.assertEqual(native.route(original), {'model': 'chat-model', 'base_url': 'http://127.0.0.1:17832/v1', 'billing': 'local'})
        for bad in (dict(route, billing='local'), dict(route, base_url='http://192.0.2.1/v1'),
                    dict(route, api_key='not-allowed')):
            original['dot']['development']['route'] = bad
            with self.assertRaises(ValueError):
                development.model_config(original)

    def test_gateway_limits_and_response_checks(self):
        card = self.card()
        route = {'id': 'scnet', 'model': 'scnet-max', 'base_url': 'https://example.invalid/v1', 'billing': 'free',
                 'proof_digest': 'f' * 64, 'proof_expires': int(time.time()) + 60}
        card['budget']['requests'] = 2
        card['budget']['tokens'] = 100
        seen = []

        def transport(payload, route_arg):
            seen.append(route_arg['id'])
            return {'model': 'scnet-max', 'usage': {'input_tokens': 10, 'output_tokens': 20}}

        gateway = development.ModelGateway(card, route, transport)
        gateway.request({'input': 'a'})
        gateway.request({'input': 'b'})
        with self.assertRaises(development.DevError) as caught:
            gateway.request({'input': 'c'})
        self.assertEqual(caught.exception.code, 'request_limit')
        self.assertEqual(seen, ['scnet', 'scnet'])

        def bad_model(payload, route_arg):
            return {'model': 'paid-other', 'usage': {'input_tokens': 1, 'output_tokens': 1}}

        with self.assertRaises(development.DevError) as caught:
            development.ModelGateway(card, route, bad_model).request({})
        self.assertEqual(caught.exception.code, 'response_mismatch')

        def redirect(payload, route_arg):
            return {'model': 'scnet-max', 'redirect': True, 'usage': {'input_tokens': 1, 'output_tokens': 1}}

        with self.assertRaises(development.DevError) as caught:
            development.ModelGateway(card, route, redirect).request({})
        self.assertEqual(caught.exception.code, 'redirect_refused')

        def missing_usage(payload, route_arg):
            return {'model': 'scnet-max'}

        with self.assertRaises(development.DevError) as caught:
            development.ModelGateway(card, route, missing_usage).request({})
        self.assertEqual(caught.exception.code, 'usage_unknown')


class SupervisorCommandBindingTests(unittest.TestCase):
    def test_node_binary_must_be_verified_by_operator(self):
        from vardnox.dot.dev_supervisor import Supervisor, ProtocolError
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'node'
            path.write_bytes(b'fixture')
            path.chmod(0o555)
            runner = Supervisor.__new__(Supervisor)
            runner.node = str(path)
            runner.node_sha256 = _sha(path.read_bytes())
            runner.node_sha256 = '0'*64
            with self.assertRaises(ProtocolError):
                runner._verify_node()

    def test_fixed_id_must_match_exact_sealed_argv(self):
        from vardnox.dot.dev_supervisor import _validate_job, ProtocolError
        argv = ['/runtime/bin/python3', '-I', '-B', '-S', '/checks/check.py']
        commands = {'target': {'argv': argv[:-1] + ['/checks/{check}']}}
        job = {'type': 'test_job', 'job_nonce': 'a' * 32, 'seq': 1, 'command_id': 'target',
               'timeout_seconds': 5, 'files': {'a.py': 'eA=='}, 'checks': {'check.py': 'eA=='},
               'argv': argv, 'limits': {'cpu': 1, 'cpu_seconds': 5, 'memory_mb': 128,
                                       'pids': 32, 'disk_mb': 8, 'output_bytes': 1024}}
        self.assertEqual(_validate_job(job, commands), job)
        for wrong in (None, argv + ['different_test'], argv[:-1] + ['/checks/other.py']):
            with self.subTest(wrong=wrong):
                with self.assertRaisesRegex(ProtocolError, 'command_argv_mismatch'):
                    _validate_job(dict(job, argv=wrong), commands)


class RecoveryAndSchemaTests(DevelopmentBase):
    def test_recovery_isolates_interrupted_development_workspace(self):
        box, card = self.prepare()
        task_id = self.submit(box, card)['after']['id']
        caller = {}

        def crashing(session):
            caller['run'] = session.ctx.run
            raise RuntimeError('crash after claim')

        with patch.object(development, 'make_runner', return_value=self.runner), \
                patch.object(development, 'make_driver', side_effect=lambda *a, **k: crashing):
            background.process_one(self.home, self.state)
        # Simulate a hard worker restart while the task was mid-run.
        self.db.execute("UPDATE tasks SET status='running' WHERE id=?", (task_id,))
        self.db.execute("UPDATE dot_runs SET status='running',lease_until=? WHERE task_id=?", (time.time() + 60, task_id))
        self.db.execute("UPDATE dot_job_runs SET stage='edit',closed=0 WHERE task_id=?", (task_id,))
        manager = management.Management(self.home, self.state)
        try:
            manager.recover()
        finally:
            manager.close()
        row = self.task(task_id)
        self.assertEqual(row['status'], 'needs_review')
        ws = self.db.execute('SELECT status FROM dot_dev_workspaces WHERE task_id=?', (task_id,)).fetchone()
        self.assertEqual(ws[0], 'isolated')
        run = self.latest_run(task_id)
        self.assertEqual(run['status'], 'needs_review')
        self.assertEqual(run['closed'], 0)

    def test_v10_snapshot_upgrades_to_v11_preserving_rows_and_indexes(self):
        rows = self.db.execute('SELECT id,task,status,queue_role FROM tasks ORDER BY id').fetchall()
        snapshot = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'v10.sqlite3'
        with closing(sqlite3.connect(self.home / 'tasks/state.sqlite3')) as source:
            with closing(sqlite3.connect(snapshot)) as target:
                source.backup(target)
        # Downgrade the copy to a real v10 shape: drop v11 tables, restore 2-role CHECKs.
        db = sqlite3.connect(snapshot)
        db.row_factory = sqlite3.Row
        for table in ('dot_dev_repos', 'dot_dev_cards', 'dot_dev_defs', 'dot_dev_workspaces',
                      'dot_dev_blobs', 'dot_dev_checks', 'dot_dev_evidence', 'dot_dev_reviews',
                      'dev_policy_state', 'dev_policy_days', 'dev_policy_events', 'dev_model_cooldowns'):
            db.execute(f'DROP TABLE IF EXISTS "{table}"')
        store._replace_check(db, 'tasks', "CHECK(queue_role IN ('research','chat','development'))",
                             "CHECK(queue_role IN ('research','chat'))")
        store._replace_check(db, 'dot_upstream_requests', "CHECK(role IN ('chat','research','development'))",
                             "CHECK(role IN ('chat','research'))")
        db.execute('PRAGMA user_version=10')
        db.commit()
        db.close()
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        home = scratch / 'home'
        initialize(home)
        (home / 'config.toml').write_text(self.config_path.read_text())
        shutil.copyfile(snapshot, home / 'tasks/state.sqlite3')
        upgraded = State(home)
        try:
            self.assertEqual(upgraded.db.execute('PRAGMA user_version').fetchone()[0], 11)
            after = upgraded.db.execute('SELECT id,task,status,queue_role FROM tasks ORDER BY id').fetchall()
            self.assertEqual([tuple(r) for r in rows], [tuple(r) for r in after])
            indexes = {r[0] for r in upgraded.db.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='tasks'")}
            self.assertIn('one_queued_per_schedule', indexes)
            self.assertIn('queue_role_due', indexes)
            # The widened CHECKs accept development while old values stay valid.
            upgraded.db.execute("INSERT INTO tasks(task,due,queue_role) VALUES('x',1,'development')")
            upgraded.db.execute("DELETE FROM tasks WHERE task='x'")
            upgraded.db.execute("""INSERT INTO dot_upstream_requests
                (request_id,role,attempt_id,task_id,run_id,model,status,created)
                VALUES('req-dev', 'development', 1, 1, 1, 'm', 'completed', 1)""")
            upgraded.db.execute("DELETE FROM dot_upstream_requests WHERE request_id='req-dev'")
        finally:
            upgraded.db.close()

    def test_merge_and_portable_refuse_development_records(self):
        box, card = self.prepare()
        self.submit(box, card)
        source = self.home / 'tasks/state.sqlite3'
        with closing(sqlite3.connect(source)) as db:
            db.row_factory = sqlite3.Row
            self.assertTrue(merge.has_development_records(db))
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / 'out'
        scratch.mkdir()
        dest = scratch / 'merge-out'
        with self.assertRaises(ValueError) as caught:
            merge.merge([{'label': 'src', 'database': str(source)}], dest)
        self.assertEqual(str(caught.exception), 'development_records_unsupported')
        with self.assertRaises(ValueError) as caught:
            portable_transfer(self.home, scratch / 'copy-out')
        self.assertEqual(str(caught.exception), 'development_records_unsupported')

    def test_development_attempt_uses_separate_ledger_and_shared_cap(self):
        from vardnox.core.policy import load_policy
        config = read_config(self.home)
        settings = load_policy(config)
        policy = Policy(self.db, 'development')
        policy.configure(settings, time.time())
        from vardnox.core.policy import utc_day
        from vardnox.dot import budget
        before = Policy(self.db, 'research').used(utc_day(time.time()))
        inner = State(self.home)
        try:
            with inner.write_transaction():
                attempt = budget.reserve(inner, config, task_id=4242, run_id=7, role='development')
            row = inner.db.execute('SELECT * FROM call_attempts WHERE id=?', (attempt,)).fetchone()
            self.assertEqual(row['task_id'], 4242)
            day = row['day']
            self.assertEqual(Policy(inner.db, 'development').used(day), 1)
            self.assertEqual(Policy(inner.db, 'research').used(day), before + 0)
            total = management.shared_used(inner.db, time.time())
            self.assertGreaterEqual(total, 1)
        finally:
            inner.db.close()


def portable_transfer(source, destination):
    from vardnox.dot import portable
    return portable.transfer(source, destination, mode='copy')


if __name__ == '__main__':
    unittest.main()
