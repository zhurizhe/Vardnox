"""Allow-listed independent systemd jobs: registry, observation and fixed actions.

The registry is operator configuration (``[dot] external_jobs = [...]``). Each
entry binds a stable job key to one host/scope/unit kind, its owner binding and
the explicitly allowed actions. The chat side never passes arbitrary units,
commands, paths or environments; anything not registered and allow-listed is
refused. Queries observe systemd read-only; actions are recorded before they
are attempted and read back afterwards, distinguishing requested, applied and
unconfirmed outcomes.
"""

import json
import re
import socket
import subprocess
import time

from ..core.governance import read_config
from . import access, operations, store

UNIT_RE = re.compile(r'[A-Za-z0-9@_.-]{1,120}\.(timer|service)\Z')
ACTIONS = ('pause_future', 'resume_future', 'stop_current')
ENTRY_KEYS = {'key', 'host', 'scope', 'unit', 'unit_kind', 'owner', 'actions'}
SCOPE = ('user', 'system')
DEFAULT_MAX_AGE = 300

TOOLS = {
    'vardnox_jobs': ('jobs',
        'Read registered systemd jobs visible to this owner: timer/service state, next trigger, current run, last result and allowed actions. Observation only; never starts or stops anything',
        {'type': 'object', 'properties': {'keyword': {'type': 'string', 'maxLength': 200},
                                          'limit': {'type': 'integer', 'minimum': 1, 'maximum': 50}},
         'additionalProperties': False}),
    'vardnox_job_action': ('jobs',
        'Request a fixed action on a registered job key and version. For stop_current include the exact invocation_id from the service observation. Timer start/stop only changes runtime state.',
        {'type': 'object', 'properties': {
            'job_key': {'type': 'string', 'minLength': 1},
            'version': {'type': 'integer', 'minimum': 1},
            'invocation_id': {'type': 'string', 'minLength': 1},
            'action': {'type': 'string', 'enum': list(ACTIONS)}},
         'required': ['job_key', 'version', 'action'], 'additionalProperties': False}),
}


def specs():
    return [dict(type='function', name=name, description=description, inputSchema=schema)
            for name, (permission, description, schema) in TOOLS.items()]


def systemctl(args, timeout=8):
    """Fixed systemctl invocation; returns CompletedProcess-like result."""
    try:
        return subprocess.run(['systemctl', *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(['systemctl', *args], 124, '', 'timeout')
    except OSError as exc:
        return subprocess.CompletedProcess(['systemctl', *args], 127, '', str(exc))


def _parse_show(text):
    values = {}
    for line in (text or '').splitlines():
        if '=' in line:
            key, value = line.split('=', 1)
            values[key.strip()] = value.strip()
    return values


def _local(entry):
    return entry.get('host') in ('local', 'localhost', socket.gethostname())


def observe(entry, runner=None):
    """Read current systemd state for one registered job (read-only)."""
    if not _local(entry):
        return {'status': 'unavailable', 'error': 'nonlocal_job_host'}
    runner = runner or systemctl
    unit = entry['unit']
    scope = entry['scope']
    if entry['unit_kind'] == 'timer':
        props = 'Id,ActiveState,SubState,UnitFileState,NextElapseUSecRealtime,NextElapseUSecMonotonic,LastTriggerUSec'
    else:
        props = 'Id,ActiveState,SubState,MainPID,InvocationID,ExecMainStartTimestamp,ExecMainStatus,Result,ActiveEnterTimestamp'
    cmd = (['--user'] if scope == 'user' else []) + ['show', unit, '--property=' + props]
    result = runner(cmd)
    if result.returncode != 0:
        return {'status': 'unavailable', 'error': (result.stderr or result.stdout or 'systemctl_failed').strip()[:300]}
    data = _parse_show(result.stdout)
    if not data.get('Id') or data.get('Id') != unit:
        return {'status': 'missing', 'error': 'unit_not_found'}
    observed = {
        'status': 'observed', 'sampled_at': time.time(),
        'unit': unit, 'scope': scope, 'kind': entry['unit_kind'],
        'active_state': data.get('ActiveState'), 'sub_state': data.get('SubState'),
        'unit_file_state': data.get('UnitFileState'),
    }
    if entry['unit_kind'] == 'timer':
        def timestamp(key):
            value = (data.get(key) or '').strip()
            return value if value.lower() not in ('', '0', 'n/a', 'infinity', 'never') else None

        realtime = timestamp('NextElapseUSecRealtime')
        monotonic = timestamp('NextElapseUSecMonotonic')
        # systemd renders monotonic timestamps as elapsed time since boot, not
        # wall-clock timestamps or time remaining. Preserve both clock domains;
        # do not compare or convert them using the wall clock.
        observed.update(timer_enabled=data.get('UnitFileState') in ('enabled', 'enabled-runtime'),
                        next_trigger=realtime or monotonic,
                        next_trigger_clock='realtime' if realtime else ('monotonic' if monotonic else None),
                        next_trigger_realtime=realtime, next_trigger_monotonic=monotonic,
                        last_trigger=timestamp('LastTriggerUSec'))
    else:
        try:
            pid = int(data.get('MainPID') or 0)
        except ValueError:
            pid = None
        try:
            exit_status = int(data.get('ExecMainStatus') or 0)
        except ValueError:
            exit_status = None
        observed.update(service_running=data.get('ActiveState') == 'active',
                        invocation_id=data.get('InvocationID') or None,
                        process_stopped=data.get('MainPID') == '0',
                        main_pid=pid or None,
                        active_since=data.get('ActiveEnterTimestamp') or None,
                        exec_main_status=exit_status, result=data.get('Result') or None)
    return observed


def registry(config):
    """Validate operator job declarations; fail closed on malformed entries."""
    values = config.get('dot', {}).get('external_jobs', [])
    if not isinstance(values, list):
        raise ValueError('invalid_external_jobs')
    result = []
    seen = set()
    for entry in values:
        if not isinstance(entry, dict) or entry.keys() != ENTRY_KEYS:
            raise ValueError('invalid_external_job_entry')
        if not isinstance(entry['key'], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', entry['key']):
            raise ValueError('invalid_external_job_key')
        if entry['key'] in seen:
            raise ValueError('duplicate_external_job_key')
        seen.add(entry['key'])
        if entry['scope'] not in SCOPE or entry['unit_kind'] not in ('timer', 'service'):
            raise ValueError('invalid_external_job_scope')
        match = UNIT_RE.fullmatch(entry['unit'] or '')
        if not match or match.group(1) != entry['unit_kind']:
            raise ValueError('invalid_external_job_unit')
        if not isinstance(entry['host'], str) or not entry['host']:
            raise ValueError('invalid_external_job_host')
        if not isinstance(entry['owner'], str):
            raise ValueError('invalid_external_job_owner')
        try:
            store.binding_for(entry['owner'])
        except ValueError:
            raise ValueError('invalid_external_job_owner') from None
        actions = entry['actions']
        if (not isinstance(actions, list) or any(a not in ACTIONS for a in actions)
                or len(actions) != len(set(actions))):
            raise ValueError('invalid_external_job_actions')
        result.append(dict(entry, actions=sorted(actions)))
    return result


def sync(home, state, now=None):
    """Reconcile the durable registry with trusted configuration."""
    now = time.time() if now is None else now
    entries = registry(read_config(home))
    with state.write_transaction():
        current = {row['job_key']: dict(row) for row in state.db.execute('SELECT * FROM dot_external_jobs')}
        keys = {entry['key'] for entry in entries}
        for entry in entries:
            actions = json.dumps(entry['actions'])
            old = current.get(entry['key'])
            if old is None:
                state.db.execute('''INSERT INTO dot_external_jobs(job_key,host,scope,unit,unit_kind,owner,actions,watch_only,managed_by,version,registered)
                    VALUES(?,?,?,?,?,?,?,0,'systemd',1,?)''',
                    (entry['key'], entry['host'], entry['scope'], entry['unit'], entry['unit_kind'],
                     entry['owner'], actions, now))
            elif (old['host'], old['scope'], old['unit'], old['unit_kind'], old['owner'], old['actions']) != (
                    entry['host'], entry['scope'], entry['unit'], entry['unit_kind'], entry['owner'], actions):
                state.db.execute('''UPDATE dot_external_jobs SET host=?,scope=?,unit=?,unit_kind=?,owner=?,actions=?,
                    version=version+1 WHERE job_key=?''',
                    (entry['host'], entry['scope'], entry['unit'], entry['unit_kind'], entry['owner'], actions, entry['key']))
                state.db.execute('DELETE FROM dot_external_job_state WHERE job_key=?', (entry['key'],))
        for key in set(current) - keys:
            state.db.execute('DELETE FROM dot_external_jobs WHERE job_key=?', (key,))
            state.db.execute('DELETE FROM dot_external_job_state WHERE job_key=?', (key,))
    return entries


def allowed_actions(entry):
    return json.loads(entry['actions']) if isinstance(entry['actions'], str) else entry['actions']


def visible_entries(state, caller_owner, caller_scope, *, keyword=None, limit=20):
    rows = [dict(r) for r in state.db.execute('SELECT * FROM dot_external_jobs ORDER BY job_key')]
    binding = access.binding_of(caller_owner)
    result = []
    for row in rows:
        try:
            same = access.binding_of(row['owner']) == binding
        except ValueError:
            same = False
        if not same:
            continue
        if keyword and keyword.lower() not in (row['job_key'] + ' ' + row['unit']).lower():
            continue
        result.append(row)
    return result[:limit]


def _verbs(entry, action):
    """Map an allow-listed action to fixed systemctl verbs on its unit."""
    if not isinstance(entry.get('unit'), str) or not UNIT_RE.fullmatch(entry['unit']):
        raise ValueError('invalid_external_job_unit')
    if entry.get('scope') not in SCOPE:
        raise ValueError('invalid_external_job_scope')
    prefix = ['--user'] if entry['scope'] == 'user' else []
    if action == 'pause_future':
        if entry['unit_kind'] != 'timer':
            raise ValueError('action_not_supported')
        return prefix + ['stop', entry['unit']]
    if action == 'resume_future':
        if entry['unit_kind'] != 'timer':
            raise ValueError('action_not_supported')
        return prefix + ['start', entry['unit']]
    if action == 'stop_current':
        if entry['unit_kind'] != 'service':
            raise ValueError('action_not_supported')
        return prefix + ['stop', entry['unit']]
    raise ValueError('action_not_allowed')


def apply_action(entry, action, runner=None, *, invocation_id=None):
    """Attempt one allow-listed action; read back and classify the outcome."""
    runner = runner or systemctl
    if not _local(entry):
        raise ValueError('nonlocal_job_host')
    argv = _verbs(entry, action)
    if action == 'stop_current':
        before = observe(entry, runner)
        if (not invocation_id or before.get('invocation_id') != invocation_id
                or before.get('active_state') not in ('activating', 'active', 'reloading')):
            return {'state': 'failed', 'detail': 'invocation_changed_or_unavailable',
                    'applied': False, 'observation': before}
    result = runner(argv)
    if result.returncode == 124:
        return {'state': 'unconfirmed', 'detail': 'timeout', 'applied': None}
    if result.returncode != 0:
        error = (result.stderr or result.stdout or f'exit {result.returncode}').strip()[:300]
        # A failed stop/start might still have changed state; read back to know.
        after = observe(entry, runner)
        applied = _applied(entry, action, after)
        return {'state': 'applied' if applied else 'failed', 'detail': error, 'applied': applied, 'observation': after}
    after = observe(entry, runner)
    applied = _applied(entry, action, after)
    return {'state': 'applied' if applied else 'unconfirmed', 'detail': None,
            'applied': applied, 'observation': after}


def _applied(entry, action, observed):
    if observed.get('status') != 'observed':
        return None
    if action == 'stop_current':
        return observed.get('active_state') in ('inactive', 'failed') and observed.get('process_stopped')
    if action == 'pause_future':
        return observed.get('active_state') in ('inactive', 'failed', 'dead')
    if action == 'resume_future':
        return observed.get('active_state') == 'active'
    return False


class Jobs:
    """Job view for the chat tool surface."""

    def __init__(self, box):
        self.box = box
        self.home, self.state = box.home, box.state

    def dispatch(self, name, args, call_id):
        permission, _, schema = TOOLS[name]
        operations.validate(args, schema)
        if not store.authorised(self.home, self.box.owner):
            raise ValueError('unauthorised')
        if permission not in operations.permissions(read_config(self.home)):
            raise ValueError('permission_changed')
        if name == 'vardnox_job_action':
            return operations.Operations(self.box).job_action(args, call_id)
        sync(self.home, self.state)
        entries = visible_entries(self.state, self.box.owner, self.box.scope,
                                  keyword=args.get('keyword'), limit=args.get('limit', 20))
        result = []
        now = time.time()
        for entry in entries:
            observed = observe(entry)
            with self.state.write_transaction():
                previous = self.state.db.execute('SELECT * FROM dot_external_job_state WHERE job_key=?',
                                                 (entry['job_key'],)).fetchone()
                last = None
                if previous and previous['data']:
                    try:
                        last = dict(json.loads(previous['data']), sampled_at=previous['observed'])
                    except ValueError:
                        last = None
            if observed.get('status') == 'observed':
                with self.state.write_transaction():
                    self.state.db.execute('''INSERT INTO dot_external_job_state(job_key,observed,data,error)
                        VALUES(?,?,?,NULL) ON CONFLICT(job_key) DO UPDATE SET observed=excluded.observed,
                        data=excluded.data, error=NULL''',
                        (entry['job_key'], observed['sampled_at'], json.dumps(observed, ensure_ascii=False)))
                shown = observed
                shown['stale'] = False
            else:
                shown = dict(last or {})
                shown.update(status=observed.get('status'), error=observed.get('error'),
                             observed_at=now, stale=True, last_observation=last,
                             sampled_at=last.get('sampled_at') if last else None)
            result.append({
                'job_key': entry['job_key'], 'version': entry['version'], 'host': entry['host'],
                'scope': entry['scope'], 'unit': entry['unit'], 'unit_kind': entry['unit_kind'],
                'watch_only': bool(entry['watch_only']), 'allowed_actions': allowed_actions(entry),
                'observation': shown,
            })
        return {'jobs': result, 'observed_at': now}


def perform_action(entry, action, runner=None, *, invocation_id=None):
    return apply_action(entry, action, runner, invocation_id=invocation_id)
