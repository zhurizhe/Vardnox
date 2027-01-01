"""One-use confirmations for local capabilities. No model-supplied approval field."""
import hashlib
import json

from ..core.governance import read_config
from . import operations, store


def required(config, permission):
    values = config["dot"].get("confirm", [])
    if not isinstance(values, list) or any(v not in ("tasks", "schedules") for v in values):
        raise ValueError("invalid_confirmation_config")
    return permission in values


def request(state, row, receipt_id, name, payload, now):
    if len(payload) > 3200:
        raise ValueError("action_too_long_for_confirmation")
    expires = now + 600
    key = state.db.execute("INSERT INTO dot_approvals(operation_id,payload,expires) VALUES(?,?,?)",
                           (receipt_id, payload, expires)).lastrowid
    body = (f"待确认的本地操作 #{key}（10 分钟内有效，无新增费用）\n{name}\n{payload}\n"
            f"请在本条所在会话回复「批准操作 #{key}」或「拒绝操作 #{key}」。")
    delivery = store.deliver(state, row, f"dot-approve:{key}", body, now=now)
    state.db.execute("UPDATE dot_approvals SET delivery_id=? WHERE id=?", (delivery, key))
    return dict(status="pending_approval", approval_id=key, receipt_id=receipt_id,
                expires=expires, changed=False, request_id=row["id"])


def decide(home, state, incoming, key, approve, now):
    from .tools import Toolbox
    db = state.db
    a = db.execute("""SELECT a.*,p.inbox_id,p.name,p.digest,d.state AS delivery,d.display_kind
        FROM dot_approvals a JOIN dot_operations p ON p.id=a.operation_id
        JOIN deliveries d ON d.id=a.delivery_id WHERE a.id=? AND a.status='pending'""", (key,)).fetchone()
    unknown = "没有与这条消息匹配的待审批操作。"
    if not a:
        return unknown
    req = db.execute("SELECT * FROM dot_inbox WHERE id=?", (a["inbox_id"],)).fetchone()
    if (req["owner"] != incoming["owner"] or req["thread_ts"] != incoming["thread_ts"]
            or (incoming["scope"] != req["scope"] and not
                (req["scope"] == "main" and incoming["scope"] == "thread:" + req["thread_ts"]))):
        return unknown
    current = db.execute("SELECT branch FROM dot_sessions WHERE owner=? AND scope=?",
                         (req["owner"], req["scope"])).fetchone()
    receipt = {"receipt_id": a["operation_id"], "approval_id": key, "changed": False}
    config = read_config(home)
    if not approve:
        status = "rejected"
    elif now >= a["expires"] or now < a["expires"] - 600:
        status = "expired"
    elif (a["delivery"] != "sent" or a["display_kind"] != "full" or not current
          or current["branch"] != req["branch"] or req["status"] not in ("running", "completed")
          or config.get("execution_enabled") is not True or a["name"] not in operations.TOOLS
          or hashlib.sha256(a["payload"].encode()).hexdigest() != a["digest"]):
        status = "invalidated"
    else:
        capability, _, spec = operations.TOOLS[a["name"]]
        db.execute("SAVEPOINT approved_action")
        try:
            if (capability not in operations.permissions(config) or not required(config, capability)
                    or not store.authorised(home, req["owner"])):
                raise ValueError("permission_changed")
            args = json.loads(a["payload"])
            operations.validate(args, spec)
            box = Toolbox(home, state, req["owner"], req["scope"], inbox_id=req["id"], branch=req["branch"])
            receipt.update(operations.Operations(box).apply(a["name"], args, req, now, a["operation_id"]))
            status = "consumed"
        except (ValueError, OverflowError):
            db.execute("ROLLBACK TO approved_action")
            status = "invalidated"
        finally:
            db.execute("RELEASE approved_action")
    receipt["status"] = status
    db.execute("UPDATE dot_approvals SET status=?,decided=? WHERE id=?", (status, now, key))
    db.execute("UPDATE dot_operations SET receipt=? WHERE id=?",
               (json.dumps(receipt, ensure_ascii=False), a["operation_id"]))
    if status == "consumed":
        after = receipt["after"]
        return f"操作 #{key} 已执行，对象 #{after['id']} 当前版本 {after['version']}，状态 {after['status']}。"
    return f"操作 #{key} 未执行（{status}）。"
