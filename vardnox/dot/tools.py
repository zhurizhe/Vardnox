"""Small dynamic-tool registry. Identity is supplied by intake, never tool arguments."""

import os
import shutil
import time

from ..core.governance import read_config
from ..core.policy import Policy, load_policy, utc_day
from . import assets, operations, scripts, store


class Toolbox:
    def __init__(self, home, state, owner, scope, *, inbox_id=None, branch=None):
        self.home, self.state, self.owner, self.scope = home, state, owner, scope
        self.inbox_id, self.branch = inbox_id, branch
        self.permissions = operations.permissions(read_config(home))
        self.handlers = {
            "vardnox_status": ("Observe execution, workers and local attempt budget", self.status),
            "vardnox_tasks": ("Read visible tasks; optionally select an exact task id", self.tasks),
            "vardnox_schedules": ("Read visible schedules with source-qualified IDs", self.schedules),
            "vardnox_runs": ("Read visible runs and their authoritative status", self.runs),
            "vardnox_deliveries": ("Read visible delivery outcomes, without sending", self.deliveries),
            "vardnox_receipts": ("Read committed task and schedule receipts in the current visible scope", self.receipts),
        }

    def specs(self):
        reads = [dict(type="function", name=name, description=description,
                     inputSchema={"type": "object", "properties": {
                         "id": {"type": "integer", "minimum": 1}}, "additionalProperties": False})
                for name, (description, _) in self.handlers.items()]
        return reads + assets.specs(self.permissions) + (scripts.specs() if 'scripts' in self.permissions else []) + [dict(type="function", name=name, description=description, inputSchema=schema)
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
        if (name not in self.handlers or not isinstance(args, dict) or args.keys() - {"id"}
                or "id" in args and (type(args["id"]) is not int or args["id"] < 1)):
            raise ValueError("invalid_arguments")
        # Each read gets a single SQLite snapshot, with no native/model call inside it.
        with self.state.write_transaction():
            result = self.handlers[name][1](args.get("id"))
        return {"observed_at": time.time(), **result}

    def visible_tasks(self):
        db = self.state.db
        ids = {r[0] for r in db.execute("SELECT record_id FROM dot_owners WHERE kind='task' AND owner=? AND scope=?", (self.owner, self.scope))}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='slack_messages'").fetchone():
            binding, channel = store.binding_for(self.owner)
            columns = {r[1] for r in db.execute("PRAGMA table_info(slack_messages)")}
            if "conv_key" in columns and (self.scope == "main" or self.scope.startswith("thread:")):
                key = "dm:" + ":".join((*binding, channel, self.scope))
                ids.update(r[0] for r in db.execute("SELECT task_id FROM slack_messages WHERE app_id=? AND team_id=? AND user_id=? AND bot_id=? AND channel=? AND conv_key=?", (*binding, channel, key)))
        return ids

    def status(self, unused=None):
        config = read_config(self.home)
        settings = load_policy(config)
        policy = Policy(self.state.db)
        day = utc_day(time.time())
        used = policy.used(day) + Policy(self.state.db, "chat").used(day)
        blockers = policy.reasons(time.time())
        if config.get("execution_enabled") is not True:
            blockers.append("execution_disabled")
        if used >= settings.daily_call_limit and "daily_budget" not in blockers:
            blockers.append("daily_budget")
        executable = config.get("harness", {}).get("executable", "codex")
        visible = self.visible_tasks()
        workers = [dict(r) for r in self.state.db.execute("SELECT role,state,heartbeat,connection,current_task,task_deadline,progress FROM service_status")]
        for worker in workers:
            if worker['current_task'] not in visible:
                worker.update(current_task=None, task_deadline=None, progress=None)
        return {"execution_enabled": config.get("execution_enabled") is True,
                "dot_enabled": store.enabled(config), "local_attempts": used,
                "daily_call_limit": settings.daily_call_limit,
                "provider_balance": "UNKNOWN", "blockers": blockers,
                "harness_executable_available": isinstance(executable, str) and bool(shutil.which(executable)),
                "native_credential_configured": bool(os.environ.get("VARDNOX_DOT_KEY")),
                "workers": workers,
                "visible_tasks": len(visible)}

    def tasks(self, ident=None):
        rows = self.state.db.execute("SELECT id,task,status,due,started,finished,error_code,schedule_id,run_id FROM tasks ORDER BY id DESC")
        visible = self.visible_tasks()
        return {"tasks": [operations.task_record(self.state.db, r["id"]) or {**dict(r), "read_only": True}
                          for r in rows if r["id"] in visible and (ident is None or ident == r["id"])][:20]}

    def schedules(self, ident=None):
        records = []
        owners = {self.owner}
        binding, channel = store.binding_for(self.owner)
        # Main private-message sessions may inspect this same identity's main
        # schedules from another DM. Native thread scopes stay strictly local;
        # writes still require the exact original owner and scope.
        if channel.startswith("D") and self.scope == "main":
            for row in self.state.db.execute("SELECT DISTINCT owner FROM dot_owners WHERE kind IN ('schedule','rule') AND scope='main'"):
                candidate, candidate_channel = store.binding_for(row[0])
                if candidate == binding and candidate_channel.startswith("D"):
                    owners.add(row[0])
        for kind, table in (("schedule", "schedules"), ("rule", "delegation_rules")):
            placeholders = ",".join("?" for _ in owners)
            rows = self.state.db.execute(f"SELECT r.* FROM {table} r JOIN dot_owners o ON o.record_id=r.id AND o.kind=? WHERE o.owner IN ({placeholders}) AND o.scope=? ORDER BY r.id DESC LIMIT 20", (kind, *sorted(owners), self.scope))
            for row in rows:
                if ident is None or row["id"] == ident:
                    managed = operations.schedule_record(self.state.db, row["id"]) if kind == "schedule" else None
                    record = managed or {key: row[key] for key in ("id", "kind", "spec", "enabled", "next_due")}
                    records.append({**record, "source": table, "read_only": managed is None})
        return {"schedules": records}

    def receipts(self, ident=None):
        import json
        # Memory receipts include historical values and evidence. Only the
        # permission-checked memory tool may serve those, even for an exact ID.
        rows = self.state.db.execute("""SELECT p.id,p.receipt FROM dot_operations p JOIN dot_inbox i ON i.id=p.inbox_id
            WHERE i.owner=? AND i.scope=? AND p.name!='vardnox_memory_change'
            ORDER BY p.id DESC""", (self.owner, self.scope))
        return {"receipts": [json.loads(row["receipt"]) for row in rows
                             if ident is None or row["id"] == ident][:20]}

    def runs(self, ident=None):
        visible = self.visible_tasks()
        rows = self.state.db.execute("SELECT id,task_id,status,created,updated,error_code FROM runs ORDER BY id DESC")
        return {"runs": [dict(r) for r in rows if r["task_id"] in visible and (ident is None or ident == r["id"])][:20]}

    def deliveries(self, ident=None):
        visible = self.visible_tasks()
        own = {r[0] for r in self.state.db.execute("SELECT delivery_id FROM dot_inbox WHERE owner=? AND scope=?", (self.owner, self.scope))}
        own.update(r[0] for r in self.state.db.execute("SELECT delivery_id FROM dot_delivery_owners WHERE owner=? AND scope=?", (self.owner, self.scope)))
        rows = self.state.db.execute("SELECT id,task_id,state,display_kind,remote_ts,created,updated FROM deliveries ORDER BY id DESC")
        return {"deliveries": [dict(r) for r in rows if (r["task_id"] in visible or r["id"] in own) and (ident is None or ident == r["id"])][:20]}
