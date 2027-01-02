"""Small dynamic-tool registry. Identity is supplied by intake, never tool arguments."""

import json
import os
import shutil
import time

from ..core.governance import read_config
from ..core.policy import Policy, load_policy, utc_day
from . import access, assets, operations, scripts, store


INT = {'type': 'integer', 'minimum': 1}
STR = {'type': 'string', 'maxLength': 200}

READ_PROPERTIES = {
    'id': INT, 'cursor': INT, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 50},
    'status': STR, 'keyword': STR, 'source': STR, 'kind': STR,
    'task_id': INT, 'state': STR, 'inbox': INT,
}


def _read_schema(fields):
    return {'type': 'object', 'properties': {k: READ_PROPERTIES[k] for k in fields},
            'additionalProperties': False}


def _clean_args(args, fields):
    if not isinstance(args, dict) or args.keys() - set(fields):
        raise ValueError('invalid_arguments')
    for key, value in args.items():
        spec = READ_PROPERTIES[key]
        if spec['type'] == 'integer':
            if type(value) is not int or value < 1 or value > spec.get('maximum', 10 ** 9):
                raise ValueError('invalid_arguments')
        elif not isinstance(value, str) or not value or len(value) > spec['maxLength']:
            raise ValueError('invalid_arguments')
    return args


def _page(rows, cursor, limit):
    if cursor is not None:
        rows = [row for row in rows if row['id'] < cursor]
    page = rows[:limit]
    next_cursor = page[-1]['id'] if len(rows) > limit else None
    return page, next_cursor


class Toolbox:
    def __init__(self, home, state, owner, scope, *, inbox_id=None, branch=None):
        self.home, self.state, self.owner, self.scope = home, state, owner, scope
        self.inbox_id, self.branch = inbox_id, branch
        self.permissions = operations.permissions(read_config(home))
        self.read_fields = {
            "vardnox_status": (),
            "vardnox_tasks": ('id', 'cursor', 'limit', 'status', 'keyword', 'source'),
            "vardnox_schedules": ('id', 'cursor', 'limit', 'source', 'status', 'kind', 'keyword'),
            "vardnox_runs": ('id', 'cursor', 'limit', 'task_id', 'status'),
            "vardnox_deliveries": ('id', 'cursor', 'limit', 'task_id', 'state'),
            "vardnox_receipts": ('id', 'cursor', 'limit', 'keyword'),
            "vardnox_usage": ('task_id', 'inbox'),
        }
        self.handlers = {
            "vardnox_status": ("Observe execution, workers, role-scoped blockers and local attempt budget", self.status),
            "vardnox_tasks": ("Read all authorised tasks with pagination; id selects one exact task in the full authorised set with runs, deliveries and usage", self.tasks),
            "vardnox_schedules": ("Read all authorised schedules and legacy rules with pagination and source-qualified IDs", self.schedules),
            "vardnox_runs": ("Read per-claim runs with lease, progress, result and errors", self.runs),
            "vardnox_deliveries": ("Read visible delivery outcomes, without sending", self.deliveries),
            "vardnox_receipts": ("Read committed task and schedule receipts in the visible scope", self.receipts),
            "vardnox_usage": ("Read local attempts and upstream usage evidence for an authorised task or inbox; unknown upstream detail is reported as UNKNOWN", self.usage),
        }

    def specs(self):
        reads = [dict(type="function", name=name, description=description,
                     inputSchema=_read_schema(self.read_fields[name]))
                for name, (description, _) in self.handlers.items()]
        from . import jobs
        job_specs = jobs.specs() if 'jobs' in self.permissions else []
        return reads + assets.specs(self.permissions) + (scripts.specs() if 'scripts' in self.permissions else []) + job_specs + [dict(type="function", name=name, description=description, inputSchema=schema)
                        for name, (permission, description, schema) in operations.TOOLS.items()
                        if permission in self.permissions]

    def dispatch(self, name, args, call_id):
        if not store.authorised(self.home, self.owner):
            raise ValueError("unauthorised")
        if name in assets.TOOLS:
            result = assets.Assets(self).dispatch(name, args, call_id)
            if name == 'vardnox_memory_change':
                self.asset_token = assets.instructions(self.home, self.state, self.owner, self.scope)[1]
            return result
        if name in scripts.TOOLS:
            if 'scripts' not in self.permissions:
                raise ValueError('permission_changed')
            return scripts.Scripts(self).dispatch(name, args, call_id)
        if name in operations.TOOLS:
            return operations.Operations(self).run(name, args, call_id)
        from . import jobs
        if name in jobs.TOOLS:
            if 'jobs' not in self.permissions:
                raise ValueError('permission_changed')
            return jobs.Jobs(self.passes()).dispatch(name, args, call_id)
        if name not in self.handlers:
            raise ValueError("invalid_arguments")
        args = _clean_args(args, self.read_fields[name])
        if 'limit' in self.read_fields[name] and 'limit' not in args:
            args['limit'] = 20
        # Each read gets a single SQLite snapshot, with no native/model call inside it.
        with self.state.write_transaction():
            result = self.handlers[name][1](**args)
            self.state.db.execute('INSERT INTO dot_read_audit(owner,tool,detail,created) VALUES(?,?,?,?)',
                                  (self.owner, name, json.dumps(args, sort_keys=True)[:500], time.time()))
        return {"observed_at": time.time(), **result}

    def passes(self):
        return self

    # ----------------------------------------------------------- visibility
    def visible_tasks(self):
        db = self.state.db
        ids = access.owned_ids(db, 'task', self.owner, self.scope)
        if access.management_surface(self.owner, self.scope):
            ids |= access.same_binding_ids(db, 'task', self.owner)
        ids |= access.granted_ids(db, self.owner, 'task', 'view')
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='slack_messages'").fetchone():
            binding, channel = store.binding_for(self.owner)
            columns = {r[1] for r in db.execute("PRAGMA table_info(slack_messages)")}
            if "conv_key" in columns and (self.scope == "main" or self.scope.startswith("thread:")):
                key = "dm:" + ":".join((*binding, channel, self.scope))
                ids.update(r[0] for r in db.execute("SELECT task_id FROM slack_messages WHERE app_id=? AND team_id=? AND user_id=? AND bot_id=? AND channel=? AND conv_key=?", (*binding, channel, key)))
        return ids

    def _can_read_result(self, kind, ident):
        return access.can_access(self.state.db, self.owner, self.scope, kind, ident, 'read_result')

    def _metadata_only(self, record, kind):
        keep = ('id', 'status', 'due', 'source', 'read_only', 'version', 'priority', 'scope')
        return {k: record[k] for k in keep if k in record} | {'restricted': True}

    # ---------------------------------------------------------------- status
    def status(self, unused=None):
        config = read_config(self.home)
        settings = load_policy(config)
        now = time.time()
        day = utc_day(now)
        research = Policy(self.state.db, 'research')
        chat = Policy(self.state.db, 'chat')
        used = research.used(day) + chat.used(day)
        blockers = chat.reasons(now)
        if config.get("execution_enabled") is not True:
            blockers.append("execution_disabled")
        if used >= settings.daily_call_limit and "daily_budget" not in blockers:
            blockers.append("daily_budget")
        research_blockers = research.reasons(now)
        executable = config.get("harness", {}).get("executable", "codex")
        visible = self.visible_tasks()
        workers = [dict(r) for r in self.state.db.execute("SELECT role,state,heartbeat,connection,current_task,task_deadline,progress FROM service_status")]
        for worker in workers:
            if (worker['current_task'] not in visible
                    or not self._can_read_result('task', worker['current_task'])):
                worker.update(current_task=None, task_deadline=None, progress=None, redacted=True)
        try:
            from . import development as development_module
            development_on = development_module.enabled(config)
        except ValueError:
            development_on = False
        development_blockers = []
        if self.state.db.execute("PRAGMA user_version").fetchone()[0] >= 11:
            development_blockers = Policy(self.state.db, 'development').reasons(now)
        return {"execution_enabled": config.get("execution_enabled") is True,
                "dot_enabled": store.enabled(config), "local_attempts": used,
                "daily_call_limit": settings.daily_call_limit,
                "provider_balance": "UNKNOWN", "blockers": blockers,
                "research_blockers": research_blockers,
                "development_enabled": development_on,
                "development_blockers": development_blockers,
                "harness_executable_available": isinstance(executable, str) and bool(shutil.which(executable)),
                "native_credential_configured": bool(os.environ.get("VARDNOX_DOT_KEY")),
                "workers": workers,
                "visible_tasks": len(visible)}

    # ----------------------------------------------------------------- tasks
    def tasks(self, id=None, cursor=None, limit=20, status=None, keyword=None, source=None):
        db = self.state.db
        visible = self.visible_tasks()
        if id is not None:
            if id not in visible:
                return {"tasks": []}
            record = self.task_detail(id)
            return {"tasks": [record] if record else []}
        rows = db.execute("SELECT id,task,status,due,started,finished,error_code,schedule_id,run_id,queue_role FROM tasks ORDER BY id DESC").fetchall()
        records = []
        for row in rows:
            if row['id'] not in visible:
                continue
            if status is not None and row['status'] != status:
                continue
            readable = self._can_read_result('task', row['id'])
            if keyword is not None and (not readable or keyword.lower() not in (row['task'] or '').lower()):
                continue
            if source == 'legacy' and operations.task_record(db, row['id']) is not None:
                continue
            if source == 'dot' and operations.task_record(db, row['id']) is None:
                continue
            if source not in (None, 'legacy', 'dot'):
                raise ValueError('invalid_arguments')
            record = operations.task_record(db, row['id']) or {**dict(row), "read_only": True}
            if not readable:
                record = self._metadata_only(record, 'task')
            records.append(record)
        page, next_cursor = _page(records, cursor, limit)
        return {"tasks": page, "next_cursor": next_cursor}

    def task_detail(self, ident):
        db = self.state.db
        row = db.execute("SELECT id,task,status,due,started,finished,error_code,schedule_id,run_id,queue_role FROM tasks WHERE id=?", (ident,)).fetchone()
        if row is None:
            return None
        managed = operations.task_record(db, ident)
        if managed is None:
            managed = {**dict(row), "read_only": True}
        if not self._can_read_result('task', ident):
            return self._metadata_only(managed, 'task')
        record = dict(managed)
        plan_rel = db.execute("SELECT id,goal_id,plan_revision,window_start,window_end,rule_id,status,error_code,created,updated FROM runs WHERE task_id=? ORDER BY id", (ident,)).fetchall()
        plans = []
        for run in plan_rel:
            if run['goal_id'] is None:
                continue
            for row_p in db.execute("SELECT id,revision,status,plan,created FROM plans WHERE goal_id=? ORDER BY revision", (run['goal_id'],)):
                plans.append(dict(row_p, goal_id=run['goal_id']))
        record['history_runs'] = [dict(r) for r in plan_rel]
        record['plans'] = plans
        record['runs'] = [dict(r) for r in db.execute(
            """SELECT id,task_id,attempt_no,executor,lease_gen,lease_until,status,stage,
               native_thread,native_turn,progress,progress_at,progress_count,checkpoint,
               delivery_id,result,error_code,started,finished,closed,created,updated
               FROM dot_runs WHERE task_id=? ORDER BY id""", (ident,))]
        record['deliveries'] = [dict(r) for r in db.execute(
            "SELECT id,state,version,display_kind,remote_ts,reason,created,updated FROM deliveries WHERE task_id=? ORDER BY id", (ident,))]
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dot_dev_defs'").fetchone():
            definitions = db.execute("""SELECT task_id,revision,spec_id,spec_digest,workspace_id,
                branch,repo_id,commit_sha,tree_sha,approval_ref,created FROM dot_dev_defs
                WHERE task_id=? ORDER BY revision""", (ident,)).fetchall()
            if definitions:
                record['development'] = {
                    'definitions': [dict(r) for r in definitions],
                    'workspaces': [dict(r) for r in db.execute("""SELECT workspace_id,status,repo_id,
                        commit_sha,branch,created,updated FROM dot_dev_workspaces WHERE task_id=?""", (ident,))],
                    'evidence': [dict(r) for r in db.execute("""SELECT run_id,candidate_digest,
                        baseline_commit,baseline_tree,diff_digest,commands,report,sealed
                        FROM dot_dev_evidence WHERE task_id=? ORDER BY sealed""", (ident,))],
                    'reviews': [dict(r) for r in db.execute("""SELECT id,candidate_digest,reviewer,
                        decision,reason,receipt,created FROM dot_dev_reviews WHERE task_id=? ORDER BY id""", (ident,))],
                }
        record['usage'] = self._usage_record(task_id=ident)
        return record

    # ------------------------------------------------------------- schedules
    def _visible_kinds(self, kind):
        db = self.state.db
        ids = access.owned_ids(db, kind, self.owner, self.scope)
        if access.management_surface(self.owner, self.scope):
            ids |= access.same_binding_ids(db, kind, self.owner)
        ids |= access.granted_ids(db, self.owner, kind, 'view')
        return ids

    def schedules(self, id=None, cursor=None, limit=20, source=None, status=None, kind=None, keyword=None):
        db = self.state.db
        records = []
        for kind_name, table in (("schedule", "schedules"), ("rule", "delegation_rules")):
            if kind is not None and kind != kind_name:
                continue
            if source is not None and source != table:
                continue
            ids = self._visible_kinds(kind_name)
            if id is not None:
                ids = {id} & ids
            if not ids:
                continue
            # Filter inside SQL after the full authorised set is known: exact IDs
            # beyond the first page are always reachable.
            marks = ','.join('?' for _ in ids)
            rows = db.execute(f"SELECT * FROM {table} WHERE id IN ({marks}) ORDER BY id DESC", tuple(sorted(ids))).fetchall()
            for row in rows:
                if status is not None:
                    managed_row = operations.schedule_record(db, row['id']) if kind_name == 'schedule' else None
                    effective = managed_row['status'] if managed_row else ('active' if row['enabled'] else 'paused')
                    if effective != status:
                        continue
                readable = self._can_read_result(kind_name, row['id'])
                title = row['task'] if kind_name == 'schedule' else row['goal_text']
                if keyword is not None and (not readable or keyword.lower() not in (title or '').lower()):
                    continue
                managed = operations.schedule_record(db, row['id']) if kind_name == "schedule" else None
                if managed:
                    record = dict(managed)
                    record['next_due_local'] = None
                    try:
                        from . import calendar
                        record['next_due_local'] = calendar.local_iso(managed['next_due'], managed['timezone'])
                    except Exception:
                        pass
                    if id is not None:
                        record['windows'] = [dict(r) for r in db.execute(
                            "SELECT original_due,due,schedule_version,task_id,status FROM dot_schedule_windows WHERE schedule_id=? ORDER BY original_due DESC LIMIT 50", (row['id'],))]
                        record['exceptions'] = [dict(r) for r in db.execute(
                            "SELECT original_due,action,due FROM dot_schedule_exceptions WHERE schedule_id=? ORDER BY original_due", (row['id'],))]
                else:
                    record = {key: row[key] for key in ("id", "kind", "spec", "enabled", "next_due")}
                    if 'task' in row.keys():
                        record['task'] = row['task']
                record['source'] = table
                record['read_only'] = managed is None
                if not readable:
                    record = self._metadata_only(record, kind_name)
                records.append(record)
        records.sort(key=lambda r: (r['id'], r['source']), reverse=True)
        page, next_cursor = _page(records, cursor, limit)
        return {"schedules": page, "next_cursor": next_cursor}

    # ------------------------------------------------------------------ runs
    def runs(self, id=None, cursor=None, limit=20, task_id=None, status=None):
        db = self.state.db
        visible = self.visible_tasks()
        if task_id is not None:
            visible = visible & {task_id}
        records = []
        for row in db.execute("SELECT * FROM dot_runs ORDER BY id DESC").fetchall():
            if row['task_id'] not in visible:
                continue
            if id is not None and row['id'] != id:
                continue
            if status is not None and row['status'] != status:
                continue
            record = dict(row)
            if not self._can_read_result('task', row['task_id']):
                record = self._metadata_only(record, 'task')
            record['source'] = 'dot_runs'
            records.append(record)
        result = {}
        page, next_cursor = _page(records, cursor, limit)
        result['runs'] = page
        result['next_cursor'] = next_cursor
        if task_id is not None and task_id in visible and self._can_read_result('task', task_id):
            result['legacy_runs'] = [dict(r) for r in db.execute(
                "SELECT id,task_id,status,created,updated,error_code FROM runs WHERE task_id=? ORDER BY id DESC", (task_id,))]
        return result

    # ----------------------------------------------------------- deliveries
    def deliveries(self, id=None, cursor=None, limit=20, task_id=None, state=None):
        db = self.state.db
        visible = self.visible_tasks()
        own = {r[0] for r in db.execute("SELECT delivery_id FROM dot_inbox WHERE owner=? AND scope=?", (self.owner, self.scope))}
        own.update(r[0] for r in db.execute("SELECT delivery_id FROM dot_delivery_owners WHERE owner=? AND scope=?", (self.owner, self.scope)))
        if access.management_surface(self.owner, self.scope):
            for row in db.execute("SELECT delivery_id,owner FROM dot_delivery_owners"):
                try:
                    if access.binding_of(row['owner']) == access.binding_of(self.owner):
                        own.add(row['delivery_id'])
                except ValueError:
                    continue
        if task_id is not None:
            visible = visible & {task_id}
        records = []
        for row in db.execute("SELECT id,task_id,state,display_kind,remote_ts,reason,created,updated FROM deliveries ORDER BY id DESC").fetchall():
            if id is not None and row['id'] != id:
                continue
            if state is not None and row['state'] != state:
                continue
            if task_id is not None and row['task_id'] != task_id:
                continue
            if not (row['task_id'] in visible or row['id'] in own):
                continue
            records.append(dict(row))
        page, next_cursor = _page(records, cursor, limit)
        return {"deliveries": page, "next_cursor": next_cursor}

    # ------------------------------------------------------------- receipts
    def receipts(self, id=None, cursor=None, limit=20, keyword=None):
        db = self.state.db
        rows = db.execute("""SELECT p.id,p.name,p.receipt,p.created,i.owner,i.scope FROM dot_operations p
            JOIN dot_inbox i ON i.id=p.inbox_id WHERE p.name!='vardnox_memory_change' ORDER BY p.id DESC""").fetchall()
        binding = access.binding_of(self.owner)
        records = []
        for row in rows:
            if row['owner'] != self.owner or row['scope'] != self.scope:
                if not access.management_surface(self.owner, self.scope):
                    continue
                try:
                    if access.binding_of(row['owner']) != binding:
                        continue
                except ValueError:
                    continue
            if id is not None and row['id'] != id:
                continue
            if keyword is not None and keyword.lower() not in row['receipt'].lower():
                continue
            records.append((row['id'], json.loads(row['receipt'])))
        if cursor is not None:
            records = [item for item in records if item[0] < cursor]
        page = records[:limit]
        next_cursor = page[-1][0] if len(records) > limit else None
        return {"receipts": [item[1] for item in page], "next_cursor": next_cursor}

    # ---------------------------------------------------------------- usage
    def _usage_record(self, *, task_id=None, inbox=None):
        db = self.state.db
        from . import metering
        now = time.time()
        result = {'observed_at': now, 'local_attempts': [], 'upstream': 'UNKNOWN',
                  'reservations': 0, 'provider_balance': 'UNKNOWN', 'balance_sampled_at': None}
        if task_id is not None:
            attempts = [dict(r) for r in db.execute(
                "SELECT id,task_id,run_id,day,charged_at,attempt_no,alias,model,outcome,error_code,finished_at FROM call_attempts WHERE task_id=? ORDER BY id", (task_id,))]
            result['local_attempts'] = attempts
            result['reservations'] = len(attempts)
            job = operations.task_record(db, task_id)
            record = db.execute("SELECT origin_inbox FROM dot_task_meta WHERE task_id=?", (task_id,)).fetchone()
            if record is not None:
                result['origin_inbox'] = record['origin_inbox']
                result['inbox_attempts'] = [dict(r) for r in db.execute(
                    "SELECT id,inbox_id,day,charged_at,outcome,error_code,finished_at FROM dot_attempts WHERE inbox_id=? ORDER BY id", (record['origin_inbox'],))]
            has_transport = False
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='transport_requests'").fetchone():
                rows = [dict(r) for r in db.execute(
                    """SELECT request_id,provider,model,pool_key,phase,status,error_code,reserved_amount,
                       settled_amount,currency,response_id,created,updated FROM transport_requests WHERE task_id=? ORDER BY id""", (task_id,))]
                if rows:
                    has_transport = True
                    result['upstream'] = {'source': 'transport_requests', 'requests': len({r['request_id'] for r in rows}),
                                          'settled_amount': sum(r['settled_amount'] or 0 for r in rows),
                                          'rows': rows}
            native_usage = metering.summarize(db, task_id=task_id)
            if native_usage is not None:
                if has_transport:
                    native_usage['legacy_transport'] = result['upstream']
                result['upstream'] = native_usage
                has_transport = True
            pure_script = job is not None and job.get('execution_mode') == 'script'
            if not has_transport:
                if pure_script and not attempts:
                    result['upstream'] = {'source': 'none', 'requests': 0, 'reason': 'pure_script_no_model_call'}
                else:
                    result['upstream'] = 'UNKNOWN'
        if inbox is not None:
            rows = [dict(r) for r in db.execute(
                "SELECT id,inbox_id,day,charged_at,outcome,error_code,finished_at FROM dot_attempts WHERE inbox_id=? ORDER BY id", (inbox,))]
            result['local_attempts'] = rows
            result['reservations'] = len(rows)
            result['upstream'] = metering.summarize(db, inbox_id=inbox) or 'UNKNOWN'
        return result

    def usage(self, task_id=None, inbox=None):
        db = self.state.db
        if task_id is None and inbox is None:
            raise ValueError('invalid_arguments')
        if task_id is not None:
            if task_id not in self.visible_tasks() or not self._can_read_result('task', task_id):
                raise ValueError('object_not_visible')
        if inbox is not None:
            row = db.execute("SELECT owner,scope FROM dot_inbox WHERE id=?", (inbox,)).fetchone()
            if row is None:
                raise ValueError('object_not_visible')
            allowed = (row['owner'] == self.owner and row['scope'] == self.scope)
            if not allowed and access.management_surface(self.owner, self.scope):
                allowed = access.binding_of(row['owner']) == access.binding_of(self.owner)
            if not allowed:
                raise ValueError('object_not_visible')
        return self._usage_record(task_id=task_id, inbox=inbox)
