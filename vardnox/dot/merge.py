"""Rehearse a merge of multiple Vardnox sources into one inert V9 home.

Sources may be stopped homes (including shared ``[task_queue]`` V7/V8 homes),
or explicit SQLite snapshots. Sources are never modified. Identical records
(common ancestry) are imported once; same source IDs with diverged content are
reported as conflicts and never overwritten; independent sources with the same
ID get distinct new IDs. Ledgers are recorded per source; copies of one origin
select the maximum, independent origins are added conservatively.
Imported work is inert: no schedule triggers, no pending approval or delivery
can execute. Unmapped execution evidence stays in the original source.
"""

import argparse
from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
import tomllib

from ..core.state import State
from ..home import initialize
from . import assets, portable

CONFIG = ('execution_enabled = false\n[dot]\nenabled = true\npermissions = []\n')
IMPORT_REPORT = 'portability-merge.json'

# (table, id column, natural digest columns, preserve old id?, has autoincrement)
LEGACY_READONLY = ('goals', 'plans', 'runs', 'run_steps', 'run_adjustments', 'triggers',
                   'saved_plans', 'delegation_rules', 'run_baselines')


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, default=str)


def _digest(value):
    return hashlib.sha256(value if isinstance(value, bytes) else value.encode()).hexdigest()


def _row_digest(row, ignore=()):
    data = {k: row[k] for k in sorted(row) if k not in ignore}
    return _digest(_json(data))


def _tables(db):
    return [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def _columns(db, table):
    return [r[1] for r in db.execute('PRAGMA table_info("' + table.replace('"', '""') + '")')]


class Source:
    def __init__(self, spec):
        if not isinstance(spec, dict) or not spec.get('label'):
            raise ValueError('source_requires_label')
        unknown = set(spec) - {'label', 'origin', 'home', 'database', 'legacy_policy_role'}
        if unknown:
            raise ValueError('invalid_source_field')
        self.label = spec['label']
        self.origin = spec.get('origin', spec['label'])
        self.legacy_policy_role = spec.get('legacy_policy_role', 'research')
        if self.legacy_policy_role not in ('research', 'chat'):
            raise ValueError('invalid_legacy_policy_role')
        if not all(isinstance(value, str) and value.strip() for value in (self.label, self.origin)):
            raise ValueError('invalid_source_identity')
        if spec.get('home') is not None and spec.get('database') is not None:
            raise ValueError('source_needs_one_path')
        if spec.get('database') is not None:
            self.database = Path(os.path.abspath(Path(spec['database']).expanduser()))
            self.home = None
        elif spec.get('home') is not None:
            self.home = Path(os.path.abspath(Path(spec['home']).expanduser()))
            self.database = self._resolve_database()
        else:
            raise ValueError('source_requires_path')

    def _resolve_database(self):
        if not self.home.is_dir() or self.home.is_symlink():
            raise ValueError('source_home_missing')
        config_path = self.home / 'config.toml'
        database = self.home / 'tasks/state.sqlite3'
        if config_path.is_file():
            config = tomllib.loads(config_path.read_text(encoding='utf-8'))
            queue = config.get('task_queue')
            if queue is not None:
                if not isinstance(queue, dict) or not queue.get('database'):
                    raise ValueError('invalid_task_queue')
                shared = Path(queue['database'])
                if shared.is_absolute() and shared.is_file():
                    database = shared
        if not database.is_file():
            raise ValueError('source_database_missing')
        return database.resolve()

    def owner_or_local(self, owner):
        from . import store
        if isinstance(owner, str) and owner:
            try:
                store.binding_for(owner)
                return owner
            except ValueError:
                pass
        return store.owner_key(('local',) * 4, 'local')

    def snapshot(self, target):
        source = sqlite3.connect(self.database.as_uri() + '?mode=ro', uri=True)
        try:
            target_conn = sqlite3.connect(target)
            try:
                source.backup(target_conn)
            finally:
                target_conn.close()
        finally:
            source.close()
        return target


class SourceConflict(Exception):
    """Stop a divergent import before linking its children to existing records."""


class Importer:
    def __init__(self, db, report, now):
        self.db = db
        self.report = report
        self.now = now

    def map_id(self, kind, old_id):
        mapping = self.report.setdefault('_maps', {}).setdefault(kind, {})
        return mapping.get(old_id)

    def record_map(self, source, kind, old_id, digest, new_kind, new_id):
        self.db.execute('''INSERT INTO dot_source_map(source,kind,old_id,new_kind,new_id,digest,status,imported)
            VALUES(?,?,?,?,?,?,'imported',?)''', (source, kind, old_id, new_kind, new_id, digest, self.now))
        self.report.setdefault('_maps', {}).setdefault(kind, {})[old_id] = new_id

    def existing_map(self, source, kind, old_id):
        return self.db.execute("SELECT * FROM dot_source_map WHERE source=? AND kind=? AND old_id=?",
                               (source, kind, old_id)).fetchone()

    def conflict(self, source, kind, old_id, existing, digest):
        self.db.execute('''INSERT INTO dot_source_map(source,kind,old_id,new_kind,new_id,digest,status,imported)
            VALUES(?,?,?,?,?,?,'conflict',?) ON CONFLICT(source,kind,old_id) DO UPDATE SET
            digest=excluded.digest,status='conflict',imported=excluded.imported''',
                        (source, kind, old_id, existing['new_kind'], existing['new_id'], existing['digest'], self.now))
        self.report['conflicts'].append({
            'source': source, 'kind': kind, 'old_id': old_id,
            'existing_kind': existing['new_kind'], 'existing_id': existing['new_id'],
            'existing_digest': existing['digest'], 'conflicting_digest': digest,
            'resolution': 'kept existing; isolated this source update pending reconciliation',
        })

    def insert_row(self, table, row, *, keep_id=False, overrides=None):
        values = dict(row)
        if overrides:
            for key, value in overrides.items():
                if key in values or key in _columns(self.db, table):
                    values[key] = value
        columns = [c for c in values if c in _columns(self.db, table)]
        if not columns:
            return None
        if not keep_id and 'id' in columns:
            columns.remove('id')
        if keep_id and 'id' in values:
            sql = f'INSERT INTO "{table}" (' + ','.join(f'"{c}"' for c in columns) + ') VALUES (' + ','.join('?' for _ in columns) + ')'
            cur = self.db.execute(sql, tuple(values[c] for c in columns))
            return cur.lastrowid if cur.lastrowid else values.get('id')
        sql = f'INSERT INTO "{table}" (' + ','.join(f'"{c}"' for c in columns) + ') VALUES (' + ','.join('?' for _ in columns) + ')'
        return self.db.execute(sql, tuple(values[c] for c in columns)).lastrowid


def _select_source(source_conn, table):
    if table not in _tables(source_conn):
        return []
    return [dict(row) for row in source_conn.execute('SELECT * FROM "' + table.replace('"', '""') + '" ORDER BY 1')]


def _configure_stage(stage):
    initialize(stage)
    (stage / 'config.toml').write_text(CONFIG)
    os.chmod(stage / 'config.toml', 0o600)


def merge(sources, destination, *, now=None):
    """Merge snapshots into a new or existing inert merge home; return report."""
    now = time.time() if now is None else now
    destination = Path(os.path.abspath(Path(destination).expanduser()))
    if destination != destination.resolve():
        raise ValueError('Destination must not contain symlinks')
    source_specs = [s if isinstance(s, Source) else Source(s) for s in sources]
    if not source_specs:
        raise ValueError('sources_required')
    labels = [s.label for s in source_specs]
    if len(labels) != len(set(labels)):
        raise ValueError('duplicate_source_label')
    if destination.exists():
        return _merge_existing(source_specs, destination, now)
    if not destination.parent.is_dir():
        raise ValueError('Destination parent must exist')
    with tempfile.TemporaryDirectory(prefix='.dot-merge-', dir=destination.parent) as temp:
        temp = Path(temp)
        stage = temp / 'home'
        _configure_stage(stage)
        report = _import_into(stage, source_specs, now, fresh=True)
        with closing(sqlite3.connect(stage / 'tasks/state.sqlite3')) as check:
            if check.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('Destination integrity check failed')
            report['destination_inventory'] = portable._inventory(check)
        report.pop('_maps', None)
        portable._write(stage / IMPORT_REPORT, (_json(report) + '\n').encode())
        if destination.exists():
            raise ValueError('Destination appeared during merge')
        portable._publish(stage, destination)
        return report


def _merge_existing(source_specs, destination, now):
    if (destination / IMPORT_REPORT).is_file() is False:
        raise ValueError('Destination exists and is not a merge home')
    config = tomllib.loads(assets._read(destination, 'config.toml').decode())
    if config.get('execution_enabled') is not False:
        raise ValueError('Refusing incremental import into an executable home')
    database = destination / 'tasks/state.sqlite3'
    gate = sqlite3.connect(database, timeout=0, isolation_level=None)
    try:
        try:
            gate.execute('BEGIN IMMEDIATE')
        except sqlite3.OperationalError:
            raise ValueError('Destination has an active writer') from None
        if gate.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name LIKE 'frozen_%'").fetchone():
            raise ValueError('Destination is frozen')
        if 'service_status' in _tables(gate):
            for pid, state in gate.execute('SELECT pid,state FROM service_status'):
                if state == 'running' and pid:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        continue
                    except PermissionError:
                        pass
                    raise ValueError('Recorded service process is still running')
        gate.rollback()
    finally:
        gate.close()
    report = _import_into(destination, source_specs, now, fresh=False)
    with closing(sqlite3.connect(database)) as check:
        report['destination_inventory'] = portable._inventory(check)
    report.pop('_maps', None)
    temporary = destination / '.merge-report.tmp'
    if temporary.exists():
        temporary.unlink()
    portable._write(temporary, (_json(report) + '\n').encode())
    os.replace(temporary, destination / IMPORT_REPORT)
    return report


def _import_into(home, source_specs, now, fresh):
    state = State(home, dot_migrate=True)
    db = state.db
    report = {
        'mode': 'merge', 'created': now, 'execution_enabled': False,
        'sources': [], 'conflicts': [], 'unresolved': [], 'ledger': {}, 'warnings': [
            'Imported tasks and schedules are inert: no triggers, pending approvals or deliveries can execute.',
            'Ledger copies of one origin use the maximum; independent origins are added, with source evidence retained.',
            'Conflicting versions from the same origin are listed and never merged or overwritten.',
        ],
    }
    try:
        if not fresh:
            previous = json.loads(assets._read(home, IMPORT_REPORT))
            report['sources'] = previous['sources']
            report['conflicts'] = previous['conflicts']
            report['imported'] = previous.get('imported', {})
            report['unmapped'] = [item for item in previous['unresolved'] if item not in report['conflicts']]
        with tempfile.TemporaryDirectory(prefix='.dot-src-', dir=home.parent) as temp, state.write_transaction():
            if not fresh and portable._inventory(db) != previous['destination_inventory']:
                raise ValueError('destination_changed: preserve increments before reimport')
            for index, spec in enumerate(source_specs):
                for item in report['sources']:
                    if item['label'] == spec.label and item.get('legacy_policy_role', 'research') != spec.legacy_policy_role:
                        raise ValueError('source_ledger_role_changed: use a new rehearsal')
                    if item['label'] == spec.label and item['origin'] != spec.origin:
                        raise ValueError('source_origin_changed')
                    if item['origin'] != spec.origin and Path(item['database']).resolve() == spec.database.resolve():
                        raise ValueError('shared_database_requires_same_origin')
                snapshot = spec.snapshot(Path(temp) / f'{index}.sqlite3')
                with closing(sqlite3.connect(snapshot)) as src:
                    src.row_factory = sqlite3.Row
                    version = src.execute('PRAGMA user_version').fetchone()[0]
                    if version not in (7, 8, 9, 10, 11):
                        raise ValueError('Unsupported source schema: ' + str(version))
                    report['sources'] = [item for item in report['sources'] if item['label'] != spec.label]
                    report['sources'].append({'label': spec.label, 'origin': spec.origin,
                                              'schema': version, 'database': str(spec.database),
                                              'legacy_policy_role': spec.legacy_policy_role})
                    if any(item['source'] == spec.label for item in report['conflicts']):
                        continue
                    db.execute('SAVEPOINT source_import')
                    try:
                        _import_source(db, src, spec, version, report, now)
                    except SourceConflict as conflict:
                        db.execute('ROLLBACK TO source_import')
                        Importer(db, report, now).conflict(spec.label, *conflict.args)
                    finally:
                        db.execute('RELEASE source_import')
            report['ledger'] = _select_ledgers(db, report)
            _apply_readonly(db, report)
    finally:
        state.db.close()
    report['unresolved'] = list(report['conflicts']) + list(report.get('unmapped', []))
    report.pop('unmapped', None)
    return report


DEV_TABLES = ('dot_dev_cards', 'dot_dev_defs', 'dot_dev_workspaces', 'dot_dev_evidence',
              'dot_dev_reviews', 'dot_dev_blobs', 'dot_dev_repos', 'dot_dev_checks',
              'dev_policy_days', 'dev_policy_events')


def has_development_records(db, tables=None):
    """Development history cannot be replayed by an older home; refuse it whole."""
    tables = set(_tables(db)) if tables is None else set(tables)
    for table in DEV_TABLES:
        if table in tables and db.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]:
            return True
    if 'dev_policy_state' in tables:
        if db.execute('SELECT failure_count FROM dev_policy_state WHERE id=1').fetchone()[0]:
            return True
    return False


def _import_source(db, src, spec, version, report, now):
    tables = set(_tables(src))
    if has_development_records(src, tables):
        raise ValueError('development_records_unsupported')
    # These histories have no safe cross-source replay or ID mapping yet.
    # Never issue a clean reconciliation report merely because tasks copied.
    for table in ('dot_runs', 'dot_effects', 'dot_script_runs', 'dot_approvals',
                  'dot_external_job_ops', 'run_baselines'):
        if table in tables:
            count = src.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
            if count:
                item = dict(source=spec.label, table=table, count=count, resolution='retained_in_source')
                unresolved = report.setdefault('unmapped', [])
                unresolved[:] = [r for r in unresolved
                                 if (r.get('source'), r.get('table')) != (spec.label, table)]
                unresolved.append(item)
    imp = Importer(db, report, now)
    maps = report.setdefault('_maps', {})
    maps.clear()
    # Only copies with a declared common origin can share an object identity.
    siblings = {item['label'] for item in report['sources'] if item['origin'] == spec.origin}
    pending_scripts = []

    def mapped_identity(table, row):
        digest = _row_digest(row)
        old_id = row['id']
        existing = imp.existing_map(spec.label, table, old_id)
        if existing is None and len(siblings) > 1:
            candidates = db.execute("""SELECT * FROM dot_source_map WHERE kind=? AND old_id=?
                AND status='imported' ORDER BY source""", (table, old_id))
            existing = next((r for r in candidates if r['source'] in siblings), None)
        if existing is None:
            return None, digest, False
        if existing['status'] == 'conflict' or existing['digest'] != digest:
            raise SourceConflict(table, old_id, existing, digest)
        elif existing['source'] != spec.label:
            imp.record_map(spec.label, table, old_id, digest, existing['new_kind'], existing['new_id'])
        maps.setdefault(table, {})[old_id] = existing['new_id']
        return existing['new_id'], digest, True

    # 1. inbox
    if 'dot_inbox' in tables:
        inbox_map = maps.setdefault('dot_inbox', {})
        for row in _select_source(src, 'dot_inbox'):
            new_id, digest, skip = mapped_identity('dot_inbox', row)
            if skip:
                inbox_map[row['id']] = new_id
                continue
            row = dict(row)
            status = row['status']
            if row.get('control') is None and status in ('queued', 'running'):
                row['status'] = 'failed'
                row['error'] = 'imported_history'
                row['finished'] = now
            row.pop('delivery_id', None)
            new_id = imp.insert_row('dot_inbox', row, overrides={'status': row['status'], 'error': row.get('error')})
            imp.record_map(spec.label, 'dot_inbox', row['id'], digest, 'dot_inbox', new_id)
            inbox_map[row['id']] = new_id

    def remap(table, col, value):
        if value is None:
            return None
        mapping = maps.get(table, {})
        return mapping.get(value, value)

    # 2. schedules + rule meta + exceptions/windows
    if 'schedules' in tables:
        smap = maps.setdefault('schedules', {})
        for row in _select_source(src, 'schedules'):
            orig = dict(row)
            new_id, digest, skip = mapped_identity('schedules', orig)
            if skip:
                smap[orig['id']] = new_id
                continue
            row = dict(orig)
            row['enabled'] = 0
            row['last_enqueued'] = None
            new_id = imp.insert_row('schedules', row, keep_id=False)
            imp.record_map(spec.label, 'schedules', orig['id'], digest, 'schedules', new_id)
            smap[orig['id']] = new_id
    if 'schedules' in tables and 'dot_schedule_meta' in tables:
        meta_ids = {r[0] for r in db.execute('SELECT schedule_id FROM dot_schedule_meta')}
        for row in _select_source(src, 'dot_schedule_meta'):
            new_sid = maps.get('schedules', {}).get(row['schedule_id'])
            if new_sid is None or new_sid in meta_ids:
                continue
            meta = dict(row)
            meta['schedule_id'] = new_sid
            meta['status'] = 'paused'
            meta['origin_inbox'] = maps.get('dot_inbox', {}).get(meta.get('origin_inbox'), 0)
            if meta.get('script_version'):
                pending_scripts.append(('dot_schedule_meta', 'schedule_id', new_sid, meta['script_version']))
                meta['script_version'] = None
            meta['allow_scripts'] = 0
            meta['on_exception'] = 0
            imp.insert_row('dot_schedule_meta', meta)
            meta_ids.add(new_sid)
    if 'dot_schedule_exceptions' in tables:
        for row in _select_source(src, 'dot_schedule_exceptions'):
            new_sid = maps.get('schedules', {}).get(row['schedule_id'])
            if new_sid is None:
                continue
            row = dict(row)
            row['schedule_id'] = new_sid
            db.execute('INSERT OR IGNORE INTO dot_schedule_exceptions VALUES(?,?,?,?)',
                       (row['schedule_id'], row['original_due'], row['action'], row.get('due')))
    # 3. legacy rule / saved plans / goals / plans / runs
    if 'delegation_rules' in tables:
        for row in _select_source(src, 'delegation_rules'):
            orig = dict(row); new_id, digest, skip = mapped_identity('delegation_rules', orig)
            if skip:
                maps.setdefault('delegation_rules', {})[orig['id']] = new_id
                if 'schedules' in tables:
                    maps.setdefault('rules', {})[orig['id']] = new_id
                continue
            row = dict(orig); row['enabled'] = 0; row['next_due'] = orig.get('next_due')
            new_id = imp.insert_row('delegation_rules', row, keep_id=False)
            imp.record_map(spec.label, 'delegation_rules', orig['id'], digest, 'delegation_rules', new_id)
            maps.setdefault('delegation_rules', {})[orig['id']] = new_id
            if 'schedules' in tables:
                maps.setdefault('rules', {})[orig['id']] = new_id
            db.execute("INSERT OR IGNORE INTO dot_owners VALUES('rule',?,?,?)",
                       (new_id, spec.owner_or_local(orig.get('owner')), 'main'))
    if 'saved_plans' in tables:
        for row in _select_source(src, 'saved_plans'):
            orig = dict(row); new_id, digest, skip = mapped_identity('saved_plans', orig)
            if skip:
                maps.setdefault('saved_plans', {})[orig['id']] = new_id
                continue
            new_id = imp.insert_row('saved_plans', orig, keep_id=False)
            imp.record_map(spec.label, 'saved_plans', orig['id'], digest, 'saved_plans', new_id)
            maps.setdefault('saved_plans', {})[orig['id']] = new_id
    if 'goals' in tables:
        for row in _select_source(src, 'goals'):
            orig = dict(row); new_id, digest, skip = mapped_identity('goals', orig)
            if skip:
                maps.setdefault('goals', {})[orig['id']] = new_id
                continue
            row = dict(orig)
            row['saved_plan_id'] = remap('saved_plans', 'id', row.get('saved_plan_id'))
            row['rule_id'] = remap('delegation_rules', 'id', row.get('rule_id'))
            row['status'] = 'imported_history'
            new_id = imp.insert_row('goals', row, keep_id=False)
            imp.record_map(spec.label, 'goals', orig['id'], digest, 'goals', new_id)
            maps.setdefault('goals', {})[orig['id']] = new_id
    if 'plans' in tables:
        for row in _select_source(src, 'plans'):
            orig = dict(row); new_id, digest, skip = mapped_identity('plans', orig)
            if skip:
                maps.setdefault('plans', {})[orig['id']] = new_id
                continue
            row = dict(orig); row['goal_id'] = remap('goals', 'id', row.get('goal_id'))
            new_id = imp.insert_row('plans', row, keep_id=False)
            imp.record_map(spec.label, 'plans', orig['id'], digest, 'plans', new_id)
            maps.setdefault('plans', {})[orig['id']] = new_id
    # 4. tasks + metadata + owners + windows
    # Resolve the two-way tasks/runs link after both sides have new IDs.
    pending_runs = []
    if 'tasks' in tables:
        tmap = maps.setdefault('tasks', {})
        dot_meta = {r['task_id']: dict(r) for r in _select_source(src, 'dot_task_meta')} if 'dot_task_meta' in tables else {}
        for row in _select_source(src, 'tasks'):
            orig = dict(row)
            new_id, digest, skip = mapped_identity('tasks', orig)
            if skip:
                tmap[orig['id']] = new_id
                continue
            row = dict(orig)
            row['schedule_id'] = remap('schedules', 'id', row.get('schedule_id'))
            row['run_id'] = None
            terminal = row['status'] in ('succeeded', 'failed', 'cancelled')
            if not terminal:
                row['status'] = 'needs_review'
                row['error_code'] = 'imported_review'
            new_id = imp.insert_row('tasks', row, keep_id=False)
            imp.record_map(spec.label, 'tasks', orig['id'], digest, 'tasks', new_id)
            tmap[orig['id']] = new_id
            if orig.get('run_id') is not None:
                pending_runs.append((new_id, orig['run_id']))
            meta = dot_meta.get(orig['id'])
            if meta is not None:
                meta = dict(meta)
                meta['task_id'] = new_id
                meta['cancel_requested'] = 0
                meta['pause_requested'] = 0
                meta['origin_inbox'] = maps.get('dot_inbox', {}).get(meta.get('origin_inbox'), 0)
                if meta.get('script_version'):
                    pending_scripts.append(('dot_task_meta', 'task_id', new_id, meta['script_version']))
                    meta['script_version'] = None
                meta['allow_scripts'] = 0
                meta['on_exception'] = 0
                meta['asset_refs'] = '{}'
                imp.insert_row('dot_task_meta', meta)
            else:
                imp.insert_row('dot_task_meta', {'task_id': new_id, 'notify': 'always',
                                                 'origin_inbox': 0, 'execution_mode': 'harness'})
        if 'dot_schedule_windows' in tables:
            for row in _select_source(src, 'dot_schedule_windows'):
                new_sid = maps.get('schedules', {}).get(row['schedule_id'])
                if new_sid is None:
                    continue
                row = dict(row)
                row['schedule_id'] = new_sid
                row['task_id'] = remap('tasks', 'id', row.get('task_id'))
                if row['status'] not in ('succeeded', 'failed', 'cancelled'):
                    row['status'] = 'needs_review'
                db.execute('INSERT OR IGNORE INTO dot_schedule_windows VALUES(?,?,?,?,?,?)',
                           (row['schedule_id'], row['original_due'], row['due'], row['schedule_version'],
                            row['task_id'], row['status']))

    if 'runs' in tables:
        for row in _select_source(src, 'runs'):
            orig = dict(row); new_id, digest, skip = mapped_identity('runs', orig)
            if skip:
                maps.setdefault('runs', {})[orig['id']] = new_id
                continue
            row = dict(orig)
            row['goal_id'] = remap('goals', 'id', row.get('goal_id'))
            row['saved_plan_id'] = remap('saved_plans', 'id', row.get('saved_plan_id'))
            row['rule_id'] = remap('delegation_rules', 'id', row.get('rule_id'))
            if row.get('task_id') is not None:
                row['task_id'] = maps['tasks'][row['task_id']]
            row['status'] = 'needs_review'
            new_id = imp.insert_row('runs', row, keep_id=False)
            imp.record_map(spec.label, 'runs', orig['id'], digest, 'runs', new_id)
            maps.setdefault('runs', {})[orig['id']] = new_id
    if 'run_steps' in tables:
        for row in _select_source(src, 'run_steps'):
            orig = dict(row); new_id, digest, skip = mapped_identity('run_steps', orig)
            if skip:
                continue
            row = dict(orig); row['run_id'] = remap('runs', 'id', row.get('run_id'))
            new_id = imp.insert_row('run_steps', row, keep_id=False)
            imp.record_map(spec.label, 'run_steps', orig['id'], digest, 'run_steps', new_id)
    if 'run_adjustments' in tables:
        for row in _select_source(src, 'run_adjustments'):
            orig = dict(row); new_id, digest, skip = mapped_identity('run_adjustments', orig)
            if skip:
                maps.setdefault('run_adjustments', {})[orig['id']] = new_id
                continue
            row = dict(orig); row['run_id'] = remap('runs', 'id', row.get('run_id'))
            new_id = imp.insert_row('run_adjustments', row, keep_id=False)
            imp.record_map(spec.label, 'run_adjustments', orig['id'], digest, 'run_adjustments', new_id)
            maps.setdefault('run_adjustments', {})[orig['id']] = new_id
    if 'triggers' in tables:
        for row in _select_source(src, 'triggers'):
            orig = dict(row); new_id, digest, skip = mapped_identity('triggers', orig)
            if skip:
                maps.setdefault('triggers', {})[orig['id']] = new_id
                continue
            row = dict(orig)
            row['goal_id'] = remap('goals', 'id', row.get('goal_id'))
            row['run_id'] = remap('runs', 'id', row.get('run_id'))
            row['event_id'] = 'imported:' + str(spec.label) + ':' + str(row.get('event_id'))
            new_id = imp.insert_row('triggers', row, keep_id=False)
            imp.record_map(spec.label, 'triggers', orig['id'], digest, 'triggers', new_id)
            maps.setdefault('triggers', {})[orig['id']] = new_id

    for task_id, old_run in pending_runs:
        db.execute('UPDATE tasks SET run_id=? WHERE id=?', (maps['runs'][old_run], task_id))

    # 5. ownership (dot_owners / dot_delivery_owners)
    if 'dot_owners' in tables:
        for row in _select_source(src, 'dot_owners'):
            kind, record_id = row['kind'], row['record_id']
            table = {'task': 'tasks', 'schedule': 'schedules', 'rule': 'delegation_rules'}.get(kind)
            if table is None:
                continue
            new_id = maps.get(table, {}).get(record_id)
            if new_id is not None:
                db.execute('INSERT OR IGNORE INTO dot_owners VALUES(?,?,?,?)',
                           (kind, new_id, row['owner'], row['scope']))
    if 'dot_owners' not in tables:
        # Legacy V7 rows become visible to the local owner as read-only history.
        for table, kind in (('tasks', 'task'), ('schedules', 'schedule')):
            for orig in _select_source(src, table):
                new_id = maps.get(table, {}).get(orig['id'])
                if new_id:
                    db.execute('INSERT OR IGNORE INTO dot_owners VALUES(?,?,?,?)',
                               (kind, new_id, spec.owner_or_local(None), 'main'))

    # 6. approvals (facts only), attempts, inbox attempts, memory, scripts
    if 'approvals' in tables:
        for row in _select_source(src, 'approvals'):
            orig = dict(row); new_id, digest, skip = mapped_identity('approvals', orig)
            if skip:
                maps.setdefault('approvals', {})[orig['id']] = new_id
                continue
            row = dict(orig)
            row['task_id'] = remap('tasks', 'id', row.get('task_id'))
            row['run_id'] = None
            if row.get('status') in ('pending', 'approved'):
                row['status'] = 'expired'
                row['decided_at'] = now
            new_id = imp.insert_row('approvals', row, keep_id=False)
            imp.record_map(spec.label, 'approvals', orig['id'], digest, 'approvals', new_id)
            maps.setdefault('approvals', {})[orig['id']] = new_id
    if 'call_attempts' in tables:
        for row in _select_source(src, 'call_attempts'):
            orig = dict(row); new_id, digest, skip = mapped_identity('call_attempts', orig)
            if skip:
                maps.setdefault('call_attempts', {})[orig['id']] = new_id
                continue
            row = dict(orig)
            row['task_id'] = remap('tasks', 'id', row.get('task_id'))
            new_id = imp.insert_row('call_attempts', row, keep_id=False)
            imp.record_map(spec.label, 'call_attempts', orig['id'], digest, 'call_attempts', new_id)
            maps.setdefault('call_attempts', {})[orig['id']] = new_id
    if 'dot_attempts' in tables:
        for row in _select_source(src, 'dot_attempts'):
            orig = dict(row); new_id, digest, skip = mapped_identity('dot_attempts', orig)
            if skip:
                maps.setdefault('dot_attempts', {})[orig['id']] = new_id
                continue
            row = dict(orig)
            row['inbox_id'] = remap('dot_inbox', 'id', row.get('inbox_id'))
            new_id = imp.insert_row('dot_attempts', row, keep_id=False)
            imp.record_map(spec.label, 'dot_attempts', orig['id'], digest, 'dot_attempts', new_id)
            maps.setdefault('dot_attempts', {})[orig['id']] = new_id
    if 'dot_memory_versions' in tables:
        for row in _select_source(src, 'dot_memory_versions'):
            orig = dict(row); new_id, digest, skip = mapped_identity('dot_memory_versions', orig)
            if skip:
                maps.setdefault('dot_memory_versions', {})[orig['id']] = new_id
                continue
            row = dict(orig)
            row['origin_inbox'] = remap('dot_inbox', 'id', row.get('origin_inbox'))
            row['previous_id'] = remap('dot_memory_versions', 'id', row.get('previous_id'))
            new_id = imp.insert_row('dot_memory_versions', row, keep_id=False)
            imp.record_map(spec.label, 'dot_memory_versions', orig['id'], digest, 'dot_memory_versions', new_id)
            maps.setdefault('dot_memory_versions', {})[orig['id']] = new_id
    if 'dot_script_versions' in tables:
        for row in _select_source(src, 'dot_script_versions'):
            old_version = row['version']
            if row.get('task_id') is not None:
                row['task_id'] = maps['tasks'][row['task_id']]
            row['origin_inbox'] = maps.get('dot_inbox', {}).get(row.get('origin_inbox'), 0)
            row['validated_run'] = None
            row['input'] = None
            content = {k: row.get(k) for k in ('owner', 'scope', 'task_id', 'name', 'description', 'code', 'input', 'data_ref')}
            from .scripts import _digest as sdigest, _json as sjson
            version = sdigest(sjson(content))
            row['version'] = row['digest'] = version
            db.execute('''INSERT OR IGNORE INTO dot_script_versions
                (version,owner,scope,task_id,origin_inbox,name,description,code,input,data_ref,digest,created,validated_run)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,NULL)''',
                       (row['version'], row['owner'], row['scope'], row['task_id'], row['origin_inbox'],
                        row['name'], row['description'], row['code'], row['input'], row['data_ref'],
                        row['digest'], row['created']))
            maps.setdefault('dot_script_versions', {})[old_version] = version
    for table, key, ident, old_version in pending_scripts:
        mapped = maps.get('dot_script_versions', {}).get(old_version)
        if mapped is None:
            report.setdefault('unmapped', []).append(dict(source=spec.label, kind=table, id=ident,
                                                          missing_script=old_version))
        else:
            db.execute(f'UPDATE {table} SET script_version=? WHERE {key}=?', (mapped, ident))

    # 7. deliveries (never replay pending/uncertain sends)
    if 'deliveries' in tables:
        dmap = maps.setdefault('deliveries', {})
        for row in _select_source(src, 'deliveries'):
            orig = dict(row); new_id, digest, skip = mapped_identity('deliveries', orig)
            if skip:
                dmap[orig['id']] = new_id
                continue
            row = dict(orig)
            row['task_id'] = remap('tasks', 'id', row.get('task_id'))
            existing = db.execute('''SELECT id FROM deliveries WHERE app_id=? AND team_id=? AND user_id=?
                AND bot_id=? AND COALESCE(event_id,'')=? AND COALESCE(task_id,0)=? AND category=? AND version=?''',
                                  (row['app_id'], row['team_id'], row['user_id'], row['bot_id'],
                                   row.get('event_id') or '', row.get('task_id') or 0,
                                   row['category'], row['version'])).fetchone()
            if existing is not None:
                imp.record_map(spec.label, 'deliveries', orig['id'], digest, 'deliveries', existing[0])
                dmap[orig['id']] = existing[0]
                continue
            if row['state'] in ('pending', 'sending'):
                row['state'] = 'unconfirmed'
                row['reason'] = row.get('reason') or 'imported_not_sent'
            new_id = imp.insert_row('deliveries', row, keep_id=False)
            imp.record_map(spec.label, 'deliveries', orig['id'], digest, 'deliveries', new_id)
            dmap[orig['id']] = new_id
    if 'dot_delivery_owners' in tables:
        for row in _select_source(src, 'dot_delivery_owners'):
            new_id = maps.get('deliveries', {}).get(row['delivery_id'])
            if new_id is None:
                continue
            db.execute('INSERT OR IGNORE INTO dot_delivery_owners VALUES(?,?,?)',
                       (new_id, row['owner'], row['scope']))
    if 'dot_operations' in tables and 'dot_inbox' in tables:
        for row in _select_source(src, 'dot_operations'):
            orig = dict(row)
            new_inbox = maps.get('dot_inbox', {}).get(orig['inbox_id'])
            if new_inbox is None:
                continue
            exists = db.execute('SELECT 1 FROM dot_operations WHERE inbox_id=? AND call_id=?',
                                (new_inbox, orig['call_id'])).fetchone()
            if exists:
                continue
            db.execute('''INSERT INTO dot_operations(inbox_id,call_id,name,digest,receipt,created)
                VALUES(?,?,?,?,?,?)''', (new_inbox, orig['call_id'], orig['name'], orig['digest'],
                                         orig['receipt'], orig['created']))

    # 8. router ledger evidence. Legacy V8 chat-only deployments charged the
    # generic policy_days table. Only an explicit source declaration backed by
    # exact, exclusively chat attempts may reclassify it; no guess by label.
    if spec.legacy_policy_role == 'chat':
        if (version != 8 or 'dot_attempts' not in tables or 'call_attempts' not in tables
                or 'policy_days' not in tables
                or src.execute('SELECT COUNT(*) FROM call_attempts').fetchone()[0] != 0
                or ('chat_policy_days' in tables and src.execute(
                    'SELECT COUNT(*) FROM chat_policy_days').fetchone()[0] != 0)):
            raise ValueError('legacy_chat_ledger_not_exclusive')
        billed = {r['day']: r['used'] for r in _select_source(src, 'policy_days') if r['used']}
        attempts = dict(src.execute('SELECT day, COUNT(*) FROM dot_attempts GROUP BY day'))
        if billed != attempts:
            raise ValueError('legacy_chat_ledger_attempt_mismatch')
    for table in ('policy_days', 'chat_policy_days'):
        if table in tables:
            ledger = 'chat' if table == 'chat_policy_days' else spec.legacy_policy_role
            for row in _select_source(src, table):
                db.execute('''INSERT OR REPLACE INTO dot_ledger_import(source,ledger,day,used,imported)
                    VALUES(?,?,?,?,?)''',
                           (spec.label, ledger, row['day'], row['used'], now))

    # 9. quota/transport evidence (no tokens consumed, ids remapped)
    if 'quota_pools' in tables:
        for row in _select_source(src, 'quota_pools'):
            orig = dict(row)
            exists = db.execute('SELECT 1 FROM quota_pools WHERE pool_key=?', (spec.label + ':' + orig['pool_key'],)).fetchone()
            if exists:
                continue
            row = dict(orig)
            row['pool_key'] = spec.label + ':' + orig['pool_key']
            imp.insert_row('quota_pools', row, keep_id=False)
    if 'transport_requests' in tables:
        for row in _select_source(src, 'transport_requests'):
            orig = dict(row); new_id, digest, skip = mapped_identity('transport_requests', orig)
            if skip:
                maps.setdefault('transport_requests', {})[orig['id']] = new_id
                continue
            row = dict(orig)
            row['request_id'] = spec.label + ':' + str(orig['request_id'])
            row['task_id'] = remap('tasks', 'id', row.get('task_id'))
            row['run_id'] = remap('runs', 'id', row.get('run_id'))
            if row.get('pool_key'):
                row['pool_key'] = spec.label + ':' + row['pool_key']
            new_id = imp.insert_row('transport_requests', row, keep_id=False)
            imp.record_map(spec.label, 'transport_requests', orig['id'], digest, 'transport_requests', new_id)
            maps.setdefault('transport_requests', {})[orig['id']] = new_id

    if 'dot_upstream_requests' in tables:
        for row in _select_source(src, 'dot_upstream_requests'):
            orig = dict(row); new_id, digest, skip = mapped_identity('dot_upstream_requests', orig)
            if skip:
                maps.setdefault('dot_upstream_requests', {})[orig['id']] = new_id
                continue
            row = dict(orig)
            row['request_id'] = spec.label + ':' + str(orig['request_id'])
            row['task_id'] = remap('tasks', 'id', row['task_id'])
            row['inbox_id'] = remap('dot_inbox', 'id', row['inbox_id'])
            row['run_id'] = maps.get('dot_runs', {}).get(row['run_id']) # Unmerged run history stays in the source.
            row['attempt_id'] = remap('dot_attempts' if row['role'] == 'chat' else 'call_attempts',
                                      'id', row['attempt_id'])
            new_id = imp.insert_row('dot_upstream_requests', row, keep_id=False)
            imp.record_map(spec.label, 'dot_upstream_requests', orig['id'], digest, 'dot_upstream_requests', new_id)
            maps.setdefault('dot_upstream_requests', {})[orig['id']] = new_id

    report.setdefault('imported', {})[spec.label] = {
        'tasks': len(maps.get('tasks', {})), 'schedules': len(maps.get('schedules', {})),
        'deliveries': len(maps.get('deliveries', {})), 'runs': len(maps.get('runs', {})),
        'inbox': len(maps.get('dot_inbox', {})),
    }


def _select_ledgers(db, report):
    """Maximum per origin/day, sum independent origins, preserve each source."""
    result = {}
    origins = {s['label']: s['origin'] for s in report['sources']}
    days = {}
    for row in db.execute('SELECT source,ledger,day,used FROM dot_ledger_import ORDER BY day, ledger, source'):
        key = (row['ledger'], row['day'])
        origin = origins[row['source']]
        by_origin = days.setdefault(key, {})
        by_origin[origin] = max(by_origin.get(origin, 0), row['used'])
        result.setdefault(row['ledger'], {}).setdefault(row['day'], {})[row['source']] = row['used']
    for (ledger, day), by_origin in days.items():
        selected = sum(by_origin.values())
        table = 'chat_policy_days' if ledger == 'chat' else 'policy_days'
        db.execute(f'INSERT INTO {table}(day,used) VALUES(?,?) ON CONFLICT(day) DO UPDATE SET used=?',
                   (day, selected, selected))
    result['selected'] = {
        ledger: {day: sum(by_origin.values()) for (item_ledger, day), by_origin in days.items() if item_ledger == ledger}
        for ledger in ('research', 'chat')
    }
    result['by_origin'] = {
        ledger: {day: by_origin for (item_ledger, day), by_origin in days.items() if item_ledger == ledger}
        for ledger in ('research', 'chat')
    }
    return result


def _apply_readonly(db, report):
    legitimate = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    try:
        db.execute("UPDATE schedules SET enabled=0 WHERE id IN (SELECT schedule_id FROM dot_schedule_meta)")
        db.execute("UPDATE dot_schedule_meta SET status='paused' WHERE status='active'")
    except sqlite3.IntegrityError:
        pass  # An earlier import already froze these rows.
    for table in LEGACY_READONLY:
        if table in legitimate and table not in report.get('_readonly', set()):
            portable._readonly(db, table)
            report.setdefault('_readonly', set()).add(table)
    for table in ('tasks', 'schedules', 'approvals', 'deliveries', 'call_attempts', 'dot_inbox', 'dot_operations'):
        if table in legitimate:
            maximum = db.execute(f'SELECT coalesce(max(id),0) FROM "{table}"').fetchone()[0]
            if maximum:
                # Refresh the bound in the same transaction as the incremental import.
                for event in ('update', 'delete'):
                    db.execute(f'DROP TRIGGER IF EXISTS "portable_{table}_{event}"')
                portable._readonly(db, table, f'OLD.id<={maximum}')
    report.pop('_readonly', None)


def rollback_merge(destination, original_source, *, now=None):
    """Rehearse rollback: restore original when nothing new exists; else freeze."""
    now = time.time() if now is None else now
    destination = Path(os.path.abspath(Path(destination).expanduser()))
    original_source = Path(os.path.abspath(Path(original_source).expanduser()))
    if not (destination / IMPORT_REPORT).is_file():
        raise ValueError('Not a merge home')
    report = json.loads(assets._read(destination, IMPORT_REPORT).decode())
    try:
        source = Source({'label': 'rollback', 'home' if original_source.is_dir() else 'database': original_source})
        if not source.database.is_file() or not any(
                source.database.resolve() == Path(item['database']).resolve() for item in report['sources']):
            raise ValueError('source_mismatch')
        with closing(sqlite3.connect(source.database.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('SELECT id FROM tasks LIMIT 1').fetchone()
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise ValueError('rollback_source_unverified') from exc
    # Compare the inventory taken under the freeze lock, not a prior sample.
    receipt = portable.freeze(destination)
    current = receipt['inventory']
    baseline = report.get('destination_inventory', {})
    increments = []
    for table, item in current.items():
        previous = baseline.get(table)
        if previous is None:
            if item['count']:
                increments.append({'table': table, 'added': item['count'], 'kind': 'new_table'})
            continue
        if item['sha256'] != previous['sha256']:
            additions = _table_additions(destination, baseline, current, table)
            increments.append({'table': table, 'count_before': previous['count'],
                               'count_after': item['count'], 'changed': True,
                               'new_rows': additions})
    if increments:
        return {'restored': False, 'destination_frozen': True, 'increments': increments,
                'original_source': str(original_source), 'receipt': receipt,
                'action': 'destination preserved read-only; original facts untouched; reconcile new objects before any re-enable'}
    return {'restored': True, 'destination_frozen': True, 'increments': [],
            'original_source': str(original_source), 'original_writable': None,
            'receipt': receipt,
            'action': 'rehearsal only: source readable, no post-merge increments; writer state not verified'}


def _table_additions(destination, baseline, current, table):
    if baseline[table]['count'] == current[table]['count']:
        return []
    with closing(sqlite3.connect(destination / 'tasks/state.sqlite3')) as db:
        if 'id' in [r[1] for r in db.execute(f'PRAGMA table_info("{table}")')]:
            rows = db.execute(f'SELECT coalesce(max(id),0) FROM "{table}"').fetchone()[0]
            return [{'table': table, 'max_id': rows, 'count_after': current[table]['count']}]
    return [{'table': table, 'count_after': current[table]['count']}]


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description='Rehearse/merge Vardnox sources into a V9 home')
    actions = parser.add_subparsers(dest='action', required=True)
    merge_cmd = actions.add_parser('merge')
    merge_cmd.add_argument('--sources', type=Path, required=True,
                           help='JSON list of {label, origin?, legacy_policy_role?, home?|database?}')
    merge_cmd.add_argument('--destination', type=Path, required=True)
    rollback_cmd = actions.add_parser('rollback')
    rollback_cmd.add_argument('--destination', type=Path, required=True)
    rollback_cmd.add_argument('--source', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.action == 'merge':
        sources = json.loads(args.sources.read_text(encoding='utf-8'))
        result = merge(sources, args.destination)
    else:
        result = rollback_merge(args.destination, args.source)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
