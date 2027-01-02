"""Trusted short transactions for Dot work and calendar operations.

Background integration: call materialize(home, state, now), then claim owned
research tasks. Join dot_task_meta for mode/script version, cancellation,
supplements and notify policy; origin_inbox points to the original reply
position. Script bindings require a tested immutable version. No script,
native/model/network call occurs here.
"""

import hashlib
import json
import time

from ..core.governance import read_config
from . import access, calendar, store


INTEGER = {'type': 'integer', 'minimum': 1}
TEXT = {'type': 'string', 'minLength': 1}
STAMP = {'type': 'number'}
FOLD = {'type': 'integer', 'enum': [0, 1]}
NOTIFY = {'type': 'string', 'enum': ['always', 'changes', 'none']}
PRIORITY = {'type': 'string', 'enum': ['low', 'normal', 'high']}
PRIORITIES = ('low', 'normal', 'high')
ASSET_REFS = {'type': 'object', 'properties': {
    kind: {'type': 'array', 'items': TEXT, 'maxItems': 20} for kind in ('memory', 'data')},
    'additionalProperties': False}
SCRIPT_FIELDS = dict(execution_mode={'type': 'string', 'enum': ['harness', 'script']},
                     script_version=TEXT, allow_scripts={'type': 'boolean'},
                     on_exception={'type': 'boolean'})
WINDOW_BATCH = 10000
RULE_FIELDS = dict(task=TEXT, kind={'type': 'string', 'enum': ['once', 'cron']},
                   spec=TEXT, timezone=TEXT, fold=FOLD, notify=NOTIFY, priority=PRIORITY,
                   asset_refs=ASSET_REFS, **SCRIPT_FIELDS)


def schema(properties, required):
    return dict(type='object', properties=properties, required=required, additionalProperties=False)


TOOLS = {
    'vardnox_task_submit': ('tasks', 'Create a task only for work the user explicitly delegated. Pass required named data and memory via asset_refs; priority is low, normal or high. Delivery is automatic to this conversation',
        schema(dict(task=TEXT, due=STAMP, priority=PRIORITY, notify=NOTIFY, asset_refs=ASSET_REFS, **SCRIPT_FIELDS), ['task'])),
    'vardnox_task_update': ('tasks', 'Change exact task ID and current version: supplement text; modify definition (task, due, priority, notify, asset_refs; unclaimed only); priority; pause; resume; cancel. Running pause/cancel are requests until the worker confirms the stop',
        schema(dict(id=INTEGER, version=INTEGER,
                    action={'type': 'string', 'enum': ['supplement', 'modify', 'priority', 'pause', 'resume', 'cancel']},
                    text=TEXT, task=TEXT, due=STAMP, priority=PRIORITY, notify=NOTIFY, asset_refs=ASSET_REFS),
               ['id', 'version', 'action'])),
    'vardnox_schedule_create': ('schedules', 'Schedule an explicitly authorised goal. spec: local ISO datetime for once, five-field cron for cron. Explicit IANA timezone. Pass all needed data and memory names in asset_refs. Keep time, addressee and notification policy out of the goal; the worker uses fields and delivers to this conversation. Ambiguous local times require fold',
        schema(dict(RULE_FIELDS, start_after=STAMP), ['task', 'kind', 'spec', 'timezone'])),
    'vardnox_schedule_update': ('schedules', 'Modify, pause, resume or cancel exact schedule ID/version in place; returns queued and already claimed effects. Resume skips paused windows',
        schema(dict(id=INTEGER, version=INTEGER, action={'type': 'string', 'enum': ['modify', 'pause', 'resume', 'cancel']},
                    changes=schema(RULE_FIELDS, [])), ['id', 'version', 'action'])),
    'vardnox_development_submit': ('development', 'Submit one immutable development task card that the trusted end prepared for this exact authorised user request. Supply only the card reference and its digest; identity, paths, argv and approval are bound by the server',
        schema(dict(spec_ref=TEXT, spec_digest=TEXT), ['spec_ref', 'spec_digest'])),
    'vardnox_schedule_exception': ('schedules', 'Move or skip one original window, identified by local_due (its local datetime in the schedule timezone) or legacy original_due epoch; the service resolves the window. Changes no future regular windows and refuses already claimed work. local_time is the replacement local datetime in the schedule timezone',
        schema(dict(id=INTEGER, version=INTEGER, original_due=STAMP, local_due=TEXT,
                    action={'type': 'string', 'enum': ['move', 'skip']}, local_time=TEXT, fold=FOLD),
               ['id', 'version', 'action'])),
}


def permissions(config):
    values = config.get('dot', {}).get('permissions', [])
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise ValueError('invalid_dot_permissions')
    return frozenset(values)


def validate(value, spec):
    kind = spec['type']
    valid = (isinstance(value, dict) if kind == 'object' else
             isinstance(value, list) if kind == 'array' else
             isinstance(value, str) if kind == 'string' else
             type(value) is bool if kind == 'boolean' else
             type(value) is int if kind == 'integer' else type(value) in (int, float))
    if not valid or 'enum' in spec and value not in spec['enum']:
        raise ValueError('invalid_arguments')
    if kind == 'object':
        if value.keys() - spec['properties'].keys() or set(spec.get('required', [])) - value.keys():
            raise ValueError('invalid_arguments')
        for key, item in value.items():
            validate(item, spec['properties'][key])
    elif kind == 'array':
        if len(value) > spec.get('maxItems', 20):
            raise ValueError('invalid_arguments')
        for item in value:
            validate(item, spec['items'])
    elif kind == 'string':
        if len(value) > 20000 or len(value.strip()) < spec.get('minLength', 0):
            raise ValueError('invalid_arguments')
    elif kind != 'boolean':
        calendar.number(value)
        if value < spec.get('minimum', float('-inf')):
            raise ValueError('invalid_arguments')


def task_record(db, ident):
    row = db.execute('''SELECT t.*,m.version,m.execution_mode,m.script_version,m.notify,
        m.origin_inbox,m.cancel_requested,m.schedule_window,m.supplement,m.allow_scripts,m.on_exception,m.asset_refs,
        m.priority,m.pause_requested,m.paused_from,
        r.stage AS execution_stage,r.native_thread,r.native_turn,r.closed AS process_closed,
        r.delivery_id AS result_delivery_id
        FROM tasks t JOIN dot_task_meta m ON m.task_id=t.id
        LEFT JOIN dot_job_runs r ON r.task_id=t.id WHERE t.id=?''', (ident,)).fetchone()
    return dict(row) if row else None


def schedule_record(db, ident):
    row = db.execute('''SELECT s.*,m.version,m.timezone,m.fold,m.status,m.notify,
        m.execution_mode,m.script_version,m.catch_up,m.origin_inbox,m.result_digest,m.coalesced_through,m.allow_scripts,m.on_exception,m.asset_refs,m.priority
        FROM schedules s JOIN dot_schedule_meta m ON m.schedule_id=s.id WHERE s.id=?''', (ident,)).fetchone()
    if not row:
        return None
    record = dict(row)
    # Earlier v8 homes can have a policy pause with stale active metadata.
    if record['auto_pause_reason'] and record['status'] == 'active':
        record['status'] = 'paused'
    return record


class Operations:
    def __init__(self, toolbox):
        self.box = toolbox
        self.home, self.state = toolbox.home, toolbox.state
        self.db = self.state.db

    def context(self, permission):
        config = read_config(self.home)
        if not store.authorised(self.home, self.box.owner):
            raise ValueError('unauthorised')
        if permission not in self.box.permissions or permission not in permissions(config):
            raise ValueError('permission_changed')
        if config.get('execution_enabled') is not True:
            raise ValueError('execution_disabled')
        row = self.db.execute('''SELECT i.* FROM dot_inbox i JOIN dot_sessions s
            ON s.owner=i.owner AND s.scope=i.scope AND s.branch=i.branch
            WHERE i.id=? AND i.owner=? AND i.scope=? AND i.branch=? AND i.status='running'
              AND i.control IS NULL''', (self.box.inbox_id, self.box.owner, self.box.scope, self.box.branch)).fetchone()
        if row is None or row['channel'] != store.binding_for(self.box.owner)[1]:
            raise ValueError('invalid_request_binding')
        return row

    def run(self, name, args, call_id):
        permission, _, spec = TOOLS[name]
        validate(args, spec)
        if not isinstance(call_id, str) or not call_id or len(call_id) > 256:
            raise ValueError('invalid_call_id')
        payload = json.dumps(args, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        with self.state.write_transaction():
            request = self.context(permission)
            old = self.db.execute('''SELECT p.* FROM dot_operation_calls c JOIN dot_operations p ON p.id=c.operation_id
                WHERE c.inbox_id=? AND c.call_id=?''', (request['id'], call_id)).fetchone()
            if old:
                if old['name'] != name or old['digest'] != digest:
                    raise ValueError('call_id_conflict')
                return json.loads(old['receipt'])
            old = self.db.execute('SELECT id,receipt FROM dot_operations WHERE inbox_id=? AND name=? AND digest=?', (request['id'], name, digest)).fetchone()
            if old:
                self.db.execute('INSERT INTO dot_operation_calls VALUES(?,?,?)', (request['id'], call_id, old['id']))
                return json.loads(old['receipt'])
            now = time.time()
            receipt_id = self.db.execute('''INSERT INTO dot_operations(inbox_id,call_id,name,digest,receipt,created)
                VALUES(?,?,?,?,?,?)''', (request['id'], call_id, name, digest, '{}', now)).lastrowid
            self.db.execute('INSERT INTO dot_operation_calls VALUES(?,?,?)', (request['id'], call_id, receipt_id))
            from . import approval
            if approval.required(read_config(self.home), permission):
                preview = None
                if name == 'vardnox_development_submit':
                    from . import development
                    preview = development.preview_for(self.db, args)
                result = approval.request(self.state, request, receipt_id, name, payload, now,
                                          preview=preview)
            else:
                result = self.apply(name, args, request, now, receipt_id)
            self.db.execute('UPDATE dot_operations SET receipt=? WHERE id=?',
                            (json.dumps(result, ensure_ascii=False), receipt_id))
            return result

    def apply(self, name, args, request, now, receipt_id):
        # Called under the same transaction as a verified dispatch or explicit decision.
        if name not in TOOLS:
            raise ValueError('invalid_tool')
        result = getattr(self, name.removeprefix('vardnox_'))(args, request, now)
        result.update(receipt_id=receipt_id, request_id=request['id'], observed_at=now)
        after = result['after']
        if name == 'vardnox_development_submit' and result['changed'] and after['notify'] != 'none':
            body = f"任务 #{after['id']} · 开发队列 · 版本 {after['version']} · {after['status']}"
            result['delivery_id'] = store.deliver(self.state, request, f'dot-operation:{receipt_id}',
                                                  body, now=now, task_id=after['id'])
        if name == 'vardnox_task_submit' and result['changed'] and after['notify'] != 'none':
            body = f"任务 #{after['id']} · 版本 {after['version']} · {after['status']}"
            result['delivery_id'] = store.deliver(self.state, request, f'dot-operation:{receipt_id}',
                                                  body, now=now, task_id=after['id'])
        return result

    def owned(self, kind, ident):
        if not access.can_access(self.db, self.box.owner, self.box.scope, kind, ident, 'manage'):
            raise ValueError('object_not_visible')
        row = task_record(self.db, ident) if kind == 'task' else schedule_record(self.db, ident)
        if not row:
            raise ValueError('legacy_object_read_only')
        return row

    def target_scope(self, kind, ident):
        return self.db.execute('SELECT owner,scope FROM dot_owners WHERE kind=? AND record_id=?',
                               (kind, ident)).fetchone()

    def updated_refs(self, kind, ident, request, refs):
        # A management DM can edit a thread object but must not lend it data.
        from .assets import validate_refs
        target = tuple(self.target_scope(kind, ident))
        if target != (request['owner'], request['scope']):
            validate_refs(self.home, self.state, request['owner'], request['scope'], refs)
        return json.dumps(validate_refs(self.home, self.state, *target, refs), sort_keys=True)

    def current(self, kind, args):
        row = self.owned(kind, args['id'])
        if row['version'] != args['version']:
            raise ValueError('version_conflict')
        return row

    def task_submit(self, args, request, now):
        from .scripts import binding
        from .assets import validate_refs
        mode, script, workspace, analysis = binding(self.home, self.db, request['owner'], request['scope'], args)
        refs = validate_refs(self.home, self.state, request['owner'], request['scope'], args.get('asset_refs', {}))
        due = calendar.number(args.get('due', now))
        cur = self.db.execute("INSERT INTO tasks(task,due,queue_role) VALUES(?,?,'research')", (args['task'], due))
        ident = cur.lastrowid
        self.db.execute("INSERT INTO dot_owners VALUES('task',?,?,?)", (ident, request['owner'], request['scope']))
        self.db.execute('''INSERT INTO dot_task_meta(task_id,notify,origin_inbox,execution_mode,script_version,allow_scripts,on_exception,asset_refs,priority)
            VALUES(?,?,?,?,?,?,?,?,?)''', (ident, args.get('notify', 'always'), request['id'], mode, script, workspace, analysis, json.dumps(refs), args.get('priority', 'normal')))
        return dict(before=None, after=task_record(self.db, ident), changed=True)

    def task_update(self, args, request, now):
        before = self.current('task', args)
        ident = before['id']
        action = args['action']
        status = before['status']
        changed = False
        if status == 'running' and before['cancel_requested'] and action != 'cancel':
            raise ValueError('cancellation_pending')
        if action == 'supplement':
            if not args.get('text'):
                raise ValueError('supplement_requires_text')
            if status in ('queued', 'deferred', 'awaiting_approval', 'running', 'paused', 'blocked'):
                self.db.execute("UPDATE dot_task_meta SET supplement=supplement || ?,version=version+1 WHERE task_id=?", ('\n' + args['text'], ident))
                changed = True
        elif action == 'cancel':
            if status not in ('succeeded', 'failed', 'cancelled', 'needs_review') and not before['cancel_requested']:
                self.db.execute('UPDATE dot_task_meta SET cancel_requested=1,pause_requested=0,version=version+1 WHERE task_id=?', (ident,))
                if status != 'running':
                    self.db.execute("UPDATE tasks SET status='cancelled',finished=? WHERE id=?", (now, ident))
                    self.db.execute("UPDATE dot_schedule_windows SET status='cancelled' WHERE task_id=?", (ident,))
                    self.db.execute("UPDATE approvals SET status='cancelled',decided_at=? WHERE task_id=? AND status IN ('pending','approved')", (now, ident))
                    self.db.execute("""UPDATE dot_runs SET status='cancelled',finished=?,updated=?,lease_until=NULL,closed=1
                        WHERE task_id=? AND status IN ('paused','blocked')""", (now, now, ident))
                changed = True
        elif action == 'modify':
            fields = {key: args[key] for key in ('task', 'due', 'priority', 'notify', 'asset_refs') if key in args}
            if not fields:
                raise ValueError('changes_required')
            if status not in ('queued', 'deferred', 'awaiting_approval', 'paused'):
                raise ValueError('task_not_editable')
            if status == 'paused' and before['paused_from'] in ('running', None) and before['pause_requested']:
                raise ValueError('pause_in_progress')
            if 'task' in fields and not fields['task'].strip():
                raise ValueError('invalid_task_text')
            if 'due' in fields:
                fields['due'] = calendar.number(fields['due'])
            if 'asset_refs' in fields:
                fields['asset_refs'] = self.updated_refs('task', ident, request, fields['asset_refs'])
            for key, value in fields.items():
                if key in ('task', 'due'):
                    self.db.execute(f'UPDATE tasks SET {key}=? WHERE id=?', (value, ident))
                else:
                    self.db.execute(f'UPDATE dot_task_meta SET {key}=? WHERE task_id=?', (value, ident))
            if 'task' in fields or 'due' in fields:
                # A changed definition cannot reuse a prior approval for other content.
                self.db.execute("UPDATE approvals SET status='cancelled',decided_at=? WHERE task_id=? AND status IN ('pending','approved')", (now, ident))
            if before['status'] == 'awaiting_approval' and ('task' in fields or 'due' in fields):
                self.db.execute("UPDATE tasks SET status='paused' WHERE id=?", (ident,))
                self.db.execute("UPDATE dot_task_meta SET paused_from='awaiting_approval' WHERE task_id=?", (ident,))
            self.db.execute('UPDATE dot_task_meta SET version=version+1 WHERE task_id=?', (ident,))
            changed = True
        elif action == 'priority':
            if args.get('priority') not in PRIORITIES:
                raise ValueError('invalid_priority')
            if status in ('succeeded', 'failed', 'cancelled', 'needs_review'):
                raise ValueError('task_ended')
            if args['priority'] != before['priority']:
                self.db.execute('UPDATE dot_task_meta SET priority=?,version=version+1 WHERE task_id=?', (args['priority'], ident))
                changed = True
        elif action == 'pause':
            if status == 'paused':
                changed = False
            elif status == 'running':
                if not before['pause_requested']:
                    self.db.execute('UPDATE dot_task_meta SET pause_requested=1,version=version+1 WHERE task_id=?', (ident,))
                    changed = True
            elif status in ('queued', 'deferred', 'awaiting_approval', 'blocked'):
                self.db.execute("UPDATE tasks SET status='paused' WHERE id=?", (ident,))
                self.db.execute("""UPDATE dot_task_meta SET paused_from=?,pause_requested=0,version=version+1
                    WHERE task_id=?""", (status, ident))
                self.db.execute("UPDATE dot_schedule_windows SET status='paused' WHERE task_id=? AND status IN ('queued','deferred')", (ident,))
                changed = True
            else:
                raise ValueError('task_ended')
        elif action == 'resume':
            if status in ('paused', 'blocked'):
                approved = self.db.execute("""SELECT status FROM approvals WHERE task_id=?
                    AND status IN ('pending','approved') ORDER BY id DESC LIMIT 1""", (ident,)).fetchone()
                if before['paused_from'] == 'awaiting_approval' and approved is None:
                    raise ValueError('approval_expired')
                target = before['paused_from'] if before['paused_from'] in ('deferred', 'awaiting_approval') else 'queued'
                if status == 'blocked':
                    target = 'queued'
                self.db.execute('UPDATE tasks SET status=? WHERE id=?', (target, ident))
                self.db.execute("""UPDATE dot_task_meta SET pause_requested=0,paused_from=NULL,version=version+1
                    WHERE task_id=?""", (ident,))
                self.db.execute("UPDATE dot_schedule_windows SET status='queued' WHERE task_id=? AND status IN ('paused','blocked')", (ident,))
                changed = True
            elif status == 'running' and before['pause_requested']:
                # Cancel a pause request before the worker confirmed any stop.
                self.db.execute('UPDATE dot_task_meta SET pause_requested=0,version=version+1 WHERE task_id=?', (ident,))
                changed = True
            elif status in ('queued', 'deferred', 'awaiting_approval'):
                changed = False
            else:
                raise ValueError('task_ended')
        return dict(before=before, after=task_record(self.db, ident), changed=changed)

    def development_submit(self, args, request, now):
        import re
        from . import development
        if not re.fullmatch(r'[0-9a-f]{64}', args['spec_digest']):
            raise ValueError('invalid_arguments')
        approval_ref = request['_approval_id'] if isinstance(request, dict) else None
        result = development.submit_card(self.state, self.home, request, args, now,
                                        approval_ref=approval_ref)
        after = task_record(self.db, result['task_id'])
        return dict(before=None, after=after, changed=True, spec_ref=result['spec_ref'],
                    spec_digest=result['spec_digest'], workspace_id=result['workspace_id'])

    def schedule_create(self, args, request, now):
        from .scripts import binding
        mode, script, workspace, analysis = binding(self.home, self.db, request['owner'], request['scope'], args)
        from .assets import validate_refs
        refs = validate_refs(self.home, self.state, request['owner'], request['scope'], args.get('asset_refs', {}))
        # start_after is an explicit calendar anchor, not execution authority.
        after = args.get('start_after', now)
        spec, due = calendar.validate(args['kind'], args['spec'], args['timezone'], after, args.get('fold'))
        if args['kind'] == 'once' and due <= now:
            raise ValueError('once_time_not_future')
        cur = self.db.execute('''INSERT INTO schedules(task,kind,spec,next_due,created,queue_role)
            VALUES(?,?,?,?,?,'research')''', (args['task'], args['kind'], spec, due, now))
        ident = cur.lastrowid
        self.db.execute('''INSERT INTO dot_schedule_meta(schedule_id,timezone,fold,notify,origin_inbox,execution_mode,script_version,allow_scripts,on_exception,asset_refs,priority)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)''', (ident, args['timezone'], args.get('fold'), args.get('notify', 'always'), request['id'], mode, script, workspace, analysis, json.dumps(refs,sort_keys=True), args.get('priority', 'normal')))
        self.db.execute("INSERT INTO dot_owners VALUES('schedule',?,?,?)", (ident, request['owner'], request['scope']))
        return dict(before=None, after=schedule_record(self.db, ident), changed=True)

    def affected(self, ident, now):
        rows = self.db.execute("SELECT id,status,due FROM tasks WHERE schedule_id=? AND status IN ('queued','deferred','running','awaiting_approval') ORDER BY id", (ident,)).fetchall()
        queued, claimed = [], []
        for row in rows:
            if row['status'] == 'running':
                claimed.append(dict(row))
            else:
                self.db.execute("UPDATE tasks SET status='cancelled',finished=? WHERE id=?", (now, row['id']))
                self.db.execute('UPDATE dot_task_meta SET version=version+1,cancel_requested=1 WHERE task_id=?', (row['id'],))
                self.db.execute("UPDATE dot_schedule_windows SET status='cancelled' WHERE task_id=?", (row['id'],))
                self.db.execute("UPDATE approvals SET status='cancelled',decided_at=? WHERE task_id=? AND status IN ('pending','approved')", (now, row['id']))
                queued.append(dict(row, status='cancelled'))
        return queued, claimed

    def schedule_update(self, args, request, now):
        before = self.current('schedule', args)
        action = args['action']
        if before['status'] in ('cancelled', 'completed') and action != 'cancel':
            raise ValueError('schedule_ended')
        fields = {key: before[key] for key in RULE_FIELDS}
        due, status = before['next_due'], before['status']
        calendar_changed = False
        if action == 'modify':
            changes = args.get('changes')
            if not changes:
                raise ValueError('changes_required')
            fields.update(changes)
            if 'asset_refs' in changes:
                fields['asset_refs'] = self.updated_refs('schedule', before['id'], request, changes['asset_refs'])
            # next_due also records a future start or an unprocessed window.
            # Non-calendar edits must not re-anchor it to the edit time.
            if any(fields[k] != before[k] for k in ('kind', 'spec', 'timezone', 'fold')):
                fields['spec'], candidate = calendar.validate(fields['kind'], fields['spec'], fields['timezone'], now, fields['fold'])
                calendar_changed = any(fields[k] != before[k] for k in ('kind', 'spec', 'timezone', 'fold'))
                if calendar_changed:
                    due = candidate
                    if fields['kind'] == 'once' and due <= now:
                        raise ValueError('once_time_not_future')
        elif args.get('changes'):
            raise ValueError('changes_only_for_modify')
        elif action == 'pause':
            status = 'paused'
        elif action == 'resume':
            status = 'active'
            if before['status'] != 'active':
                due = calendar.next_due(fields['kind'], fields['spec'], fields['timezone'], now, fields['fold'])
                if due <= now:
                    raise ValueError('once_time_elapsed')
        elif action == 'cancel':
            status = 'cancelled'
        if action in ('modify', 'resume'):
            from .scripts import binding
            binding(self.home, self.db, *self.target_scope('schedule', before['id']), fields)
        changed = status != before['status'] or any(fields[k] != before[k] for k in fields)
        queued, claimed = [], []
        if changed:
            # Clear pending exceptions only when the underlying calendar changes;
            # cancelled/paused schedules cannot generate their earlier overrides.
            if calendar_changed:
                self.db.execute('DELETE FROM dot_schedule_exceptions WHERE schedule_id=?', (before['id'],))
            if action == 'resume':
                if before['auto_pause_reason']:
                    self.db.execute('''UPDATE schedules SET failure_count=0,last_failure_task_id=NULL,
                        auto_pause_reason=NULL,auto_pause_task_id=NULL WHERE id=?''', (before['id'],))
                expired = self.db.execute('''SELECT e.* FROM dot_schedule_exceptions e
                    LEFT JOIN dot_schedule_windows w ON w.schedule_id=e.schedule_id AND w.original_due=e.original_due
                    WHERE e.schedule_id=? AND w.original_due IS NULL AND
                    ((e.action='move' AND e.due<=?) OR (e.action='skip' AND e.original_due<=?))''', (before['id'], now, now)).fetchall()
                for exception in expired:
                    self.db.execute('INSERT INTO dot_schedule_windows VALUES(?,?,?,?,?,?)',
                        (before['id'], exception['original_due'], exception['due'] or exception['original_due'], before['version'] + 1, None, 'paused_skipped'))
            if action != 'modify' or any(fields[k] != before[k] for k in fields if k != 'notify'):
                queued, claimed = self.affected(before['id'], now)
            elif fields['notify'] != before['notify']:
                self.db.execute('''UPDATE dot_task_meta SET notify=?,version=version+1
                    WHERE task_id IN (SELECT id FROM tasks WHERE schedule_id=? AND status IN ('queued','deferred'))''', (fields['notify'], before['id']))
            self.db.execute('''UPDATE schedules SET task=?,kind=?,spec=?,next_due=?,enabled=?,last_error=NULL
                WHERE id=?''', (fields['task'], fields['kind'], fields['spec'], due, int(status == 'active'), before['id']))
            self.db.execute('''UPDATE dot_schedule_meta SET version=version+1,timezone=?,fold=?,notify=?,status=?,
                execution_mode=?,script_version=?,allow_scripts=?,on_exception=?,asset_refs=?,priority=? WHERE schedule_id=?''',
                (fields['timezone'], fields['fold'], fields['notify'], status, fields['execution_mode'], fields['script_version'],
                 fields['allow_scripts'], fields['on_exception'], fields['asset_refs'], fields['priority'], before['id']))
        return dict(before=before, after=schedule_record(self.db, before['id']), changed=changed, queued=queued, claimed=claimed)

    def schedule_exception(self, args, request, now):
        before = self.current('schedule', args)
        if before['status'] != 'active':
            raise ValueError('schedule_not_active')
        original = None
        if args.get('original_due') is not None:
            original = calendar.number(args['original_due'])
        if args.get('local_due') is not None:
            resolved = calendar.resolve_window(before, args['local_due'], args.get('fold'))
            if original is not None and resolved != original:
                raise ValueError('original_due_mismatch')
            original = resolved
        if original is None:
            raise ValueError('window_identifier_required')
        if not calendar.is_window(before, original):
            raise ValueError('not_original_window')
        window = self.db.execute('SELECT w.*,t.status AS task_status FROM dot_schedule_windows w LEFT JOIN tasks t ON t.id=w.task_id WHERE w.schedule_id=? AND w.original_due=?', (before['id'], original)).fetchone()
        if window and window['task_id'] is None:
            raise ValueError('window_already_passed')
        if window and window['task_status'] not in ('queued', 'deferred', None):
            raise ValueError('already_claimed')
        if window and window['task_id'] and self.db.execute('SELECT count(*) FROM dot_schedule_windows WHERE task_id=?', (window['task_id'],)).fetchone()[0] > 1:
            raise ValueError('coalesced_window_requires_review')
        if not window and original < before['next_due']:
            raise ValueError('window_already_passed')
        due = None
        if args['action'] == 'move':
            if not args.get('local_time'):
                raise ValueError('local_time_required')
            due = calendar.local_stamp(args['local_time'], before['timezone'], args.get('fold', before['fold']))
            if due <= now:
                raise ValueError('exception_time_not_future')
        elif 'local_time' in args or 'fold' in args:
            raise ValueError('skip_has_no_replacement')
        existing = self.db.execute('SELECT action,due FROM dot_schedule_exceptions WHERE schedule_id=? AND original_due=?', (before['id'], original)).fetchone()
        changed = existing is None or (existing['action'], existing['due']) != (args['action'], due)
        queued = []
        if changed:
            self.db.execute('''INSERT INTO dot_schedule_exceptions VALUES(?,?,?,?)
                ON CONFLICT(schedule_id,original_due) DO UPDATE SET action=excluded.action,due=excluded.due''', (before['id'], original, args['action'], due))
            self.db.execute('UPDATE dot_schedule_meta SET version=version+1 WHERE schedule_id=?', (before['id'],))
            if window and window['task_id']:
                if args['action'] == 'skip':
                    self.db.execute("UPDATE tasks SET status='cancelled',finished=? WHERE id=? AND status IN ('queued','deferred')", (now, window['task_id']))
                    self.db.execute("UPDATE dot_schedule_windows SET status='skipped' WHERE schedule_id=? AND original_due=?", (before['id'], original))
                else:
                    self.db.execute("UPDATE tasks SET due=?,status='deferred' WHERE id=? AND status IN ('queued','deferred')", (due, window['task_id']))
                    self.db.execute("UPDATE dot_schedule_windows SET due=? WHERE schedule_id=? AND original_due=?", (due, before['id'], original))
                self.db.execute('UPDATE dot_task_meta SET version=version+1 WHERE task_id=?', (window['task_id'],))
                queued.append(dict(self.db.execute('SELECT id,status,due FROM tasks WHERE id=?', (window['task_id'],)).fetchone()))
        after = schedule_record(self.db, before['id'])
        original_local = calendar.local_iso(original, before['timezone'])
        replacement_local = calendar.local_iso(due, before['timezone']) if due is not None else None
        return dict(before=before, after=after, changed=changed,
                    original_due=original, original_local=original_local,
                    replacement_due=due, replacement_local=replacement_local,
                    timezone=before['timezone'], queued=queued, claimed=[])


    def job_action(self, args, call_id):
        from . import jobs
        validate(args, jobs.TOOLS['vardnox_job_action'][2])
        if not isinstance(call_id, str) or not call_id or len(call_id) > 256:
            raise ValueError('invalid_call_id')
        payload = json.dumps(args, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        with self.state.write_transaction():
            request = self.context('jobs')
            old = self.db.execute('''SELECT p.* FROM dot_operation_calls c JOIN dot_operations p ON p.id=c.operation_id
                WHERE c.inbox_id=? AND c.call_id=?''', (request['id'], call_id)).fetchone()
            if old:
                if old['name'] != 'vardnox_job_action' or old['digest'] != digest:
                    raise ValueError('call_id_conflict')
                return json.loads(old['receipt'])
            old = self.db.execute("SELECT id,receipt FROM dot_operations WHERE inbox_id=? AND name='vardnox_job_action' AND digest=?",
                                  (request['id'], digest)).fetchone()
            if old:
                self.db.execute('INSERT INTO dot_operation_calls VALUES(?,?,?)', (request['id'], call_id, old['id']))
                return json.loads(old['receipt'])
            jobs.sync(self.home, self.state)
            row = self.db.execute('SELECT * FROM dot_external_jobs WHERE job_key=?', (args['job_key'],)).fetchone()
            if row is None:
                raise ValueError('object_not_visible')
            entry = dict(row)
            try:
                same = store.binding_for(entry['owner']) == store.binding_for(request['owner'])
            except ValueError:
                same = False
            if not same:
                raise ValueError('object_not_visible')
            if entry['version'] != args['version']:
                raise ValueError('version_conflict')
            if args['action'] not in jobs.allowed_actions(entry):
                raise ValueError('action_not_allowed')
            if args['action'] == 'stop_current' and not args.get('invocation_id'):
                raise ValueError('invocation_required')
            receipt_id = self.db.execute('''INSERT INTO dot_operations(inbox_id,call_id,name,digest,receipt,created)
                VALUES(?,?,?,?,?,?)''', (request['id'], call_id, 'vardnox_job_action', digest, '{}', time.time())).lastrowid
            self.db.execute('INSERT INTO dot_operation_calls VALUES(?,?,?)', (request['id'], call_id, receipt_id))
            cached = self.db.execute('SELECT * FROM dot_external_job_state WHERE job_key=?', (entry['job_key'],)).fetchone()
            before = None
            if cached is not None and cached['data']:
                try:
                    before = dict(json.loads(cached['data']), sampled_at=cached['observed'])
                except ValueError:
                    before = None
            op_id = self.db.execute('''INSERT INTO dot_external_job_ops(job_key,action,digest,request_id,state,detail,before,created,updated)
                VALUES(?,?,?,?,'requested',?,?,?,?)''',
                (entry['job_key'], args['action'], digest, request['id'], None,
                 json.dumps(before, ensure_ascii=False) if before else None, time.time(), time.time())).lastrowid
        try:
            outcome = jobs.apply_action(entry, args['action'], invocation_id=args.get('invocation_id'))
        except ValueError as exc:
            outcome = {'state': 'failed', 'detail': str(exc), 'applied': False}
        now = time.time()
        with self.state.write_transaction():
            after = outcome.get('observation')
            self.db.execute('UPDATE dot_external_job_ops SET state=?,detail=?,after=?,updated=? WHERE id=?',
                            (outcome.get('state'), outcome.get('detail'),
                             json.dumps(after, ensure_ascii=False) if after else None, now, op_id))
            if after and after.get('status') == 'observed':
                self.db.execute('''INSERT INTO dot_external_job_state(job_key,observed,data,error)
                    VALUES(?,?,?,NULL) ON CONFLICT(job_key) DO UPDATE SET observed=excluded.observed,
                    data=excluded.data, error=NULL''',
                    (entry['job_key'], after.get('sampled_at', now), json.dumps(after, ensure_ascii=False)))
            result = dict(receipt_id=receipt_id, request_id=request['id'], job_key=entry['job_key'],
                          action=args['action'], version=entry['version'],
                          state=outcome.get('state'), detail=outcome.get('detail'),
                          changed=outcome.get('state') == 'applied', before=before, after=after,
                          allowed_actions=jobs.allowed_actions(entry), observed_at=now)
            self.db.execute('UPDATE dot_operations SET receipt=? WHERE id=?',
                            (json.dumps(result, ensure_ascii=False), receipt_id))
            return result


def materialize(home, state, now):
    """Materialize Dot windows only, once per original window; legacy is history.

    Missed regular windows coalesce to one queued task, preserving a ledger of
    each processed window. Larger backlogs use a coalesced_through watermark
    rather than create multiple catch-up tasks. Moving an exception earlier does not advance the regular
    cursor. Existing queued work is reused; running work is never rewritten.
    """
    now = calendar.number(now)
    created = []
    with state.write_transaction():
        config = read_config(home)
        blockers = state.policy.reasons(now)
        if (not store.enabled(config) or config.get('execution_enabled') is not True
                or 'schedules' not in permissions(config) or any(reason != 'daily_budget' for reason in blockers)):
            return []
        rows = state.db.execute('''SELECT s.id,o.owner,o.scope FROM schedules s JOIN dot_schedule_meta m ON m.schedule_id=s.id
            JOIN dot_owners o ON o.kind='schedule' AND o.record_id=s.id
            WHERE s.enabled=1 AND m.status='active' AND s.auto_pause_reason IS NULL ORDER BY s.next_due,s.id''').fetchall()
        for item in rows:
            if not store.authorised(home, item['owner']):
                continue
            rule = schedule_record(state.db, item['id'])
            if 'daily_budget' in blockers and rule['execution_mode'] != 'script':
                continue
            # Unmaterialized early exceptions must become due at the replacement,
            # not wait until their original scheduled time.
            early = state.db.execute('''SELECT e.original_due FROM dot_schedule_exceptions e
                LEFT JOIN dot_schedule_windows w ON w.schedule_id=e.schedule_id AND w.original_due=e.original_due
                WHERE e.schedule_id=? AND e.action='move' AND e.due<=? AND w.original_due IS NULL
                ORDER BY e.due''', (rule['id'], now)).fetchall()
            windows = [r[0] for r in early]
            cursor = rule['next_due']
            once_done = False
            calendar_error = None
            try:
                for _ in range(WINDOW_BATCH):
                    if cursor > now:
                        break
                    windows.append(cursor)
                    if rule['kind'] == 'once':
                        once_done = True
                        break
                    cursor = calendar.next_due(rule['kind'], rule['spec'], rule['timezone'], cursor, rule['fold'])
                else:
                    if cursor <= now:
                        cursor = calendar.next_due(rule['kind'], rule['spec'], rule['timezone'], now, rule['fold'])
                        state.db.execute('UPDATE dot_schedule_meta SET coalesced_through=? WHERE schedule_id=?', (now, rule['id']))
            except ValueError as exc:
                # Later windows may fail (for example a DST gap); already due
                # valid windows must still be materialized before pausing.
                calendar_error = str(exc)
            for original in sorted(set(windows)):
                if state.db.execute('SELECT 1 FROM dot_schedule_windows WHERE schedule_id=? AND original_due=?', (rule['id'], original)).fetchone():
                    continue
                exception = state.db.execute('SELECT * FROM dot_schedule_exceptions WHERE schedule_id=? AND original_due=?', (rule['id'], original)).fetchone()
                due = exception['due'] if exception and exception['action'] == 'move' else original
                if due > now:
                    # The exception table retains this window until its new due
                    # time; do not create a future queued task that could absorb
                    # another regular window under the shared queue constraint.
                    continue
                if exception and exception['action'] == 'skip':
                    status, task_id = 'skipped', None
                else:
                    # The shared index permits one queued task per schedule.
                    # Park moved tasks separately, retaining their ID, due time
                    # and supplements. Also handle moves made by older v8 builds.
                    queued = state.db.execute("SELECT id,due FROM tasks WHERE schedule_id=? AND status='queued'", (rule['id'],)).fetchone()
                    if queued and queued['due'] > now:
                        state.db.execute("UPDATE tasks SET status='deferred' WHERE id=?", (queued['id'],))
                        queued = None
                    if queued:
                        task_id, status = queued[0], 'coalesced'
                    else:
                        task_id = state.db.execute("INSERT INTO tasks(task,due,schedule_id,queue_role) VALUES(?,?,?,'research')", (rule['task'], due, rule['id'])).lastrowid
                        state.db.execute("INSERT INTO dot_owners VALUES('task',?,?,?)", (task_id, item['owner'], item['scope']))
                        state.db.execute('''INSERT INTO dot_task_meta(task_id,execution_mode,script_version,notify,origin_inbox,schedule_window,allow_scripts,on_exception,asset_refs,priority)
                            VALUES(?,?,?,?,?,?,?,?,?,?)''', (task_id, rule['execution_mode'], rule['script_version'], rule['notify'], rule['origin_inbox'], original, rule['allow_scripts'], rule['on_exception'], rule['asset_refs'], rule.get('priority', 'normal')))
                        created.append(task_id)
                        status = 'queued'
                    state.db.execute('UPDATE schedules SET last_enqueued=? WHERE id=?', (now, rule['id']))
                state.db.execute('INSERT INTO dot_schedule_windows VALUES(?,?,?,?,?,?)', (rule['id'], original, due, rule['version'], task_id, status))
            if calendar_error is not None:
                state.db.execute('UPDATE schedules SET enabled=0,last_error=? WHERE id=?', (calendar_error, rule['id']))
                state.db.execute("UPDATE dot_schedule_meta SET status='paused',version=version+1 WHERE schedule_id=?", (rule['id'],))
                continue
            if once_done and state.db.execute('SELECT 1 FROM dot_schedule_windows WHERE schedule_id=? AND original_due=?', (rule['id'], rule['next_due'])).fetchone():
                state.db.execute('UPDATE schedules SET enabled=0 WHERE id=?', (rule['id'],))
                state.db.execute("UPDATE dot_schedule_meta SET status='completed',version=version+1 WHERE schedule_id=?", (rule['id'],))
            elif cursor != rule['next_due']:
                state.db.execute('UPDATE schedules SET next_due=? WHERE id=?', (cursor, rule['id']))
    return created
