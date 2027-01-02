"""Stopped-home operations only. No provider, service, replay or old-snapshot restore.

    python -m vardnox.dot.portable migrate SOURCE NEW_HOME
    python -m vardnox.dot.portable copy SOURCE NEW_HOME
    python -m vardnox.dot.portable freeze NEW_HOME

Migrate preserves the complete v7 ledger in a separate v8 home. Copy carries
only portable assets and inert references, not an executable instance backup.
Freeze preserves the *current* ledger after new effects; it never restores an
old snapshot. Frozen homes support read-only status/SQLite inspection only.
"""

import argparse
from contextlib import ExitStack, closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import sqlite3
import stat
import tempfile
import tomllib

from ..core.state import State
from ..home import initialize
from . import assets, scripts

CONFIG = 'execution_enabled = false\n[dot]\nenabled = true\npermissions = []\n'
LEGACY = ('goals', 'plans', 'runs', 'run_steps', 'run_adjustments', 'triggers',
          'saved_plans', 'delegation_rules', 'run_baselines', 'approvals')
PORTABLE = ('tasks', 'schedules', 'dot_task_meta', 'dot_schedule_meta',
            'dot_schedule_exceptions', 'dot_schedule_windows', 'dot_owners',
            'dot_memory_versions')


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open('xb') as f:
        os.chmod(path, 0o600)
        f.write(data)


def _regular(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
        raise ValueError('Expected a private regular file: ' + str(path))


def _home(path):
    path = Path(os.path.abspath(Path(path).expanduser()))
    if path != path.resolve() or not path.is_dir():
        raise ValueError('Home must be an existing directory without symlinks')
    return path


def _tables(db):
    return [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def _quoted(name):
    return '"' + name.replace('"', '""') + '"'


def _inventory(db):
    result = {}
    for table in _tables(db):
        rows = sorted(_json(list(r)) for r in db.execute('SELECT * FROM ' + _quoted(table)))
        result[table] = dict(count=len(rows), sha256=hashlib.sha256(_json(rows).encode()).hexdigest())
    return result


@contextmanager
def stopped(home):
    """Hold every supported entry-point lock and a SQLite writer reservation.

    Operators must stop writers first; locks prevent a cooperating worker from
    starting during the operation. The SQLite reservation rejects other writers.
    No source schema/config/rows are modified, including on failure.
    """
    home = _home(home)
    config = tomllib.loads(assets._read(home, 'config.toml').decode())
    if 'task_queue' in config:
        raise ValueError('Shared task_queue homes require a separately stopped standalone copy')
    database = home / 'tasks/state.sqlite3'
    _regular(database)
    if database.parent.is_symlink():
        raise ValueError('Database directory must not be a symlink')
    for suffix in ('-wal', '-shm', '-journal'):
        sidecar = Path(str(database) + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            _regular(sidecar)
    with ExitStack() as stack:
        for name in ('runtime/worker.lock', 'runtime/slack.lock',
                     'tasks/worker-research.lock', 'tasks/worker-chat.lock'):
            path = home / name
            if not path.parent.is_dir() or path.parent.is_symlink():
                raise ValueError('Missing or unsafe lock directory')
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            lock = stack.enter_context(os.fdopen(fd, 'a'))
            _regular(path)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError('Stop all workers and bridges first') from None
        gate = sqlite3.connect(database, timeout=0, isolation_level=None)
        stack.callback(gate.close)
        try:
            gate.execute('BEGIN IMMEDIATE')
        except sqlite3.OperationalError:
            raise ValueError('Database has an active writer') from None
        if 'service_status' in _tables(gate):
            for pid, state in gate.execute('SELECT pid,state FROM service_status'):
                if state != 'running' or pid is None:
                    continue
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    continue
                except PermissionError:
                    pass
                raise ValueError('Recorded service process is still running')
        if gate.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('Source database integrity check failed')
        yield database, config, gate
        gate.rollback()


def _backup(database, output):
    source = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)
    target = sqlite3.connect(output)
    try:
        source.backup(target)
    finally:
        source.close()
        target.close()
    os.chmod(output, 0o600)


def _readonly(db, table, where='1'):
    for event in ('UPDATE', 'DELETE'):
        db.execute(f'CREATE TRIGGER IF NOT EXISTS {_quoted("portable_" + table + "_" + event.lower())} '
                   f'BEFORE {event} ON {_quoted(table)} WHEN {where} '
                   "BEGIN SELECT RAISE(ABORT,'Imported history is read-only'); END")


def _publish(stage, destination):
    """Atomic no-clobber directory rename on the supported macOS/Linux hosts."""
    import ctypes
    import sys
    library = ctypes.CDLL(None, use_errno=True)
    old, new = os.fsencode(stage), os.fsencode(destination)
    if sys.platform == 'darwin':
        result = library.renamex_np(ctypes.c_char_p(old), ctypes.c_char_p(new), 4)  # RENAME_EXCL
    elif sys.platform.startswith('linux') and hasattr(library, 'renameat2'):
        result = library.renameat2(-100, ctypes.c_char_p(old), -100, ctypes.c_char_p(new), 1)  # NOREPLACE
    else:
        raise ValueError('Atomic no-clobber rename is unavailable on this platform')
    if result:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(destination))


def _new_home(source, destination):
    source = _home(source)
    destination = Path(os.path.abspath(Path(destination).expanduser()))
    if destination != destination.resolve() or source.is_relative_to(destination) or destination.is_relative_to(source):
        raise ValueError('Source and destination must be independent, without symlinks')
    if destination.exists():
        raise ValueError('Destination must not exist; refusing to overwrite a home')
    if not destination.parent.is_dir():
        raise ValueError('Destination parent must exist')
    return source, destination


def _files(source, destination):
    records = []
    for root in ('constitution', 'identity', 'goals', 'skills', 'memory'):
        directory = source / root
        if directory.is_symlink():
            raise ValueError('Unsafe asset directory')
        for base, dirs, files in os.walk(directory, followlinks=False):
            if any((Path(base) / d).is_symlink() for d in dirs):
                raise ValueError('Unsafe asset directory')
            for name in sorted(files):
                if not name.endswith('.md'):
                    continue
                relative = (Path(base) / name).relative_to(source).as_posix()
                data = assets._read(source, relative)
                path = destination / relative
                if path.exists():
                    path.unlink()  # Only fresh initialize() defaults in private staging.
                _write(path, data)
                records.append(dict(path=relative, bytes=len(data), sha256=hashlib.sha256(data).hexdigest()))
    return records


def _insert(db, table, row):
    columns = ','.join(_quoted(k) for k in row)
    db.execute(f'INSERT INTO {_quoted(table)} ({columns}) VALUES ({",".join("?" for _ in row)})', tuple(row.values()))


def _copy_records(source, target):
    """Carry references, not past authority/results/native contexts."""
    versions = {}
    for old in source.execute('SELECT * FROM dot_script_versions'):
        row = dict(old)
        row['input'] = None  # Inline dataset bodies are deliberately excluded.
        row['validated_run'] = None
        version = scripts._digest(scripts._json(scripts._contents(row)))
        versions[row['version']] = version
        row['version'] = row['digest'] = version
        # Removing inline input can collapse otherwise distinct versions.
        if not target.execute('SELECT 1 FROM dot_script_versions WHERE version=?', (version,)).fetchone():
            _insert(target, 'dot_script_versions', row)
    for table in PORTABLE:
        for old in source.execute('SELECT * FROM ' + table):
            row = dict(old)
            if table == 'tasks':
                if row['status'] not in ('succeeded', 'failed', 'cancelled', 'needs_review'):
                    row['status'] = 'needs_review'
                for key in ('result', 'error', 'conv_key', 'run_id'):
                    row[key] = None
            elif table == 'schedules':
                row['enabled'] = 0
            elif table in ('dot_task_meta', 'dot_schedule_meta'):
                row['script_version'] = versions.get(row['script_version'])
                row['allow_scripts'] = row['on_exception'] = 0
                if table == 'dot_task_meta':
                    row['asset_refs'] = '{}'
                else:
                    row['status'] = 'paused'
            elif table == 'dot_schedule_windows' and row['status'] not in ('succeeded', 'failed', 'cancelled'):
                row['status'] = 'needs_review'
            _insert(target, table, row)
    # Origin IDs remain useful provenance, but must never bind a future intake
    # to a historical request that was intentionally excluded from this copy.
    sequence = source.execute("SELECT seq FROM sqlite_sequence WHERE name='dot_inbox'").fetchone()
    maximum = max([sequence[0] if sequence else 0] + [
        source.execute('SELECT coalesce(max(origin_inbox),0) FROM ' + table).fetchone()[0]
        for table in ('dot_task_meta', 'dot_schedule_meta', 'dot_memory_versions', 'dot_script_versions')])
    target.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('dot_inbox',?)", (maximum,))
    return versions


def _has_development(db):
    from .merge import has_development_records
    return has_development_records(db)


def transfer(source, destination, *, mode):
    """Atomically publish an inert new home; errors remove only private staging."""
    if mode not in ('migrate', 'copy'):
        raise ValueError('Unknown transfer mode')
    source, destination = _new_home(source, destination)
    with stopped(source) as (database, config, gate):
        with tempfile.TemporaryDirectory(prefix='.dot-transfer-', dir=destination.parent) as temp:
            temp = Path(temp)
            snapshot = temp / 'source.sqlite3'
            _backup(database, snapshot)
            src = sqlite3.connect(snapshot)
            src.row_factory = sqlite3.Row
            try:
                version = src.execute('PRAGMA user_version').fetchone()[0]
                if (mode == 'migrate' and version != 7) or (mode == 'copy' and version not in (8, 9, 10, 11)):
                    raise ValueError('Expected schema v7 for migrate or v8/v9/v10/v11 for copy')
                if mode == 'copy' and _has_development(src):
                    raise ValueError('development_records_unsupported')
                manifest = dict(mode=mode, source_schema=version, source=str(source),
                                execution_enabled=False, source_inventory=_inventory(src),
                                warnings=['Native sessions and credentials are not portable.',
                                          'Review bindings, data paths, permissions and every schedule before enabling execution.'])
                stage = temp / 'home'
                initialize(stage)
                (stage / 'config.toml').write_text(CONFIG)
                os.chmod(stage / 'config.toml', 0o600)
                manifest['files'] = _files(source, stage)
                if mode == 'migrate':
                    _backup(snapshot, stage / 'tasks/state.sqlite3')
                    # The new standalone Dot home owns both roles. No shared path is retained.
                    db = sqlite3.connect(stage / 'tasks/state.sqlite3')
                    db.execute('UPDATE queue_mode SET split=0 WHERE id=1')
                    db.commit()
                    db.close()
                    state = State(stage, dot_migrate=True)
                    try:
                        for table in LEGACY:
                            _readonly(state.db, table)
                        for table in ('tasks', 'schedules', 'deliveries', 'call_attempts'):
                            maximum = src.execute('SELECT coalesce(max(id),0) FROM ' + table).fetchone()[0]
                            _readonly(state.db, table, f'OLD.id<={maximum}')
                        manifest['unmapped_schedules'] = [dict(kind=table, id=r[0])
                            for table in ('schedules', 'delegation_rules')
                            for r in src.execute('SELECT id FROM ' + table + ' WHERE enabled=1')]
                        manifest['warnings'].append('Legacy records are read-only history; no old schedule or approval grants execution.')
                        migrated_inventory = _inventory(state.db)
                        for table, item in manifest['source_inventory'].items():
                            if table == 'queue_mode' or migrated_inventory[table] == item:
                                continue
                            # Schema upgrades may append nullable columns; legacy
                            # records must still match on every original column.
                            source_columns = [r[1] for r in src.execute('PRAGMA table_info(' + _quoted(table) + ')')]
                            cols = ','.join(_quoted(c) for c in source_columns)
                            rows = sorted(_json(list(r)) for r in state.db.execute('SELECT ' + cols + ' FROM ' + _quoted(table)))
                            projected = dict(count=len(rows), sha256=hashlib.sha256(_json(rows).encode()).hexdigest())
                            if projected != item:
                                raise ValueError('Migration changed legacy records: ' + table)
                    finally:
                        state.db.close()
                else:
                    state = State(stage)
                    try:
                        with state.write_transaction():
                            manifest['script_versions'] = _copy_records(src, state.db)
                    finally:
                        state.db.close()
                    manifest['warnings'].extend(['Imported tasks are history or needs_review; schedules are paused.',
                        'Script input bodies and validation were removed; restore inputs and create/test a new version.',
                        'Origin inbox IDs are provenance only; imported work needs a new trusted request before execution.'])
                registry = source / 'data/references.json'
                manifest['data'] = []
                if registry.exists() or registry.is_symlink():
                    data = assets._read(source, 'data/references.json')
                    records = assets._decode(data)
                    if not isinstance(records, list) or len(records) > 1000:
                        raise ValueError('Invalid data registry')
                    for row in records:
                        if (not isinstance(row, dict) or set(row) != {'ref', 'owner', 'path'}
                                or not all(isinstance(v, str) for v in row.values())):
                            raise ValueError('Invalid data reference')
                        path = PurePosixPath(row['path'])
                        if path.is_absolute() or not path.parts or '..' in path.parts or '\\' in row['path']:
                            raise ValueError('Unsafe data path')
                        manifest['data'].append(dict(row, status='missing_in_destination'))
                    _write(stage / 'data/references.json', data)
                    manifest['warnings'].append('Data bodies were excluded; all data references must be remapped/restored.')
                with closing(sqlite3.connect(stage / 'tasks/state.sqlite3')) as check:
                    if check.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                        raise ValueError('Destination integrity check failed')
                    manifest['destination_inventory'] = _inventory(check)
                _write(stage / 'portability.json', (_json(manifest) + '\n').encode())
                # Publish only when complete; the final atomic rename also
                # refuses a destination created after this check.
                if destination.exists():
                    raise ValueError('Destination appeared during transfer')
                _publish(stage, destination)
                return manifest
            finally:
                src.close()


def freeze(home):
    """Preserve new effects and reject all future SQLite writes, never restore v7."""
    home = _home(home)
    with stopped(home) as (database, config, gate):
        if gate.execute('PRAGMA user_version').fetchone()[0] not in (8, 9, 10, 11):
            raise ValueError('Freeze requires a Dot v8/v9/v10/v11 ledger')
        receipt = dict(mode='frozen', execution_enabled=False,
                       inventory=_inventory(gate),
                       warnings=['Current results, charges and deliveries were retained.',
                                 'No snapshot was restored. Only read-only inspection is supported.'])
        # Disable execution before freezing DML. A failure here leaves the ledger
        # intact and the home either unchanged or safely execution-disabled.
        content = assets._read(home, 'config.toml').decode()
        lines = content.splitlines(keepends=True)
        top = next((i for i, line in enumerate(lines) if line.lstrip().startswith('[')), len(lines))
        import re
        header = ''.join(lines[:top])
        if 'execution_enabled' in config:
            header, count = re.subn(r'(?m)^\s*execution_enabled\s*=\s*(?:true|false)[^\n]*',
                                    'execution_enabled = false', header)
            if count != 1:
                raise ValueError('Unsupported execution_enabled declaration')
        else:
            header = 'execution_enabled = false\n' + header
        temporary = home / '.freeze-config.tmp'
        _write(temporary, (header + ''.join(lines[top:])).encode())
        os.replace(temporary, home / 'config.toml')
        for table in _tables(gate):
            for event in ('INSERT', 'UPDATE', 'DELETE'):
                gate.execute(f'CREATE TRIGGER IF NOT EXISTS {_quoted("frozen_" + table + "_" + event)} '
                             f'BEFORE {event} ON {_quoted(table)} '
                             "BEGIN SELECT RAISE(ABORT,'Home is frozen; preserve the current ledger'); END")
        gate.commit()
        # Receipt is informational. The durable DML guards remain effective even
        # if receipt publication fails; no ledger is ever replaced.
        temporary = home / '.freeze-receipt.tmp'
        _write(temporary, (_json(receipt) + '\n').encode())
        os.replace(temporary, home / 'portability-freeze.json')
        return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    for action in ('migrate', 'copy'):
        command = actions.add_parser(action)
        command.add_argument('source', type=Path)
        command.add_argument('destination', type=Path)
    actions.add_parser('freeze').add_argument('home', type=Path)
    args = parser.parse_args(argv)
    result = (freeze(args.home) if args.action == 'freeze' else
              transfer(args.source, args.destination, mode=args.action))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
