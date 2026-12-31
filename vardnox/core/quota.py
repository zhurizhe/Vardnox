"""Provider quota pools, per-request reservations and idempotent settlement.

Amounts are integers in the smallest currency unit. Unknown cost is never
treated as free: only candidates explicitly marked pricing="free" may run
without a paid approval, and free requests still consume request counts.
"""

from dataclasses import dataclass
import sqlite3
import time
import uuid

from .policy import load_policy, utc_day


class QuotaError(RuntimeError):
    def __init__(self, code: str, message: str, *, retry_after: int | None = None,
                 approval_id: int | None = None):
        self.code = code
        self.message = message
        self.retry_after = retry_after
        self.approval_id = approval_id
        super().__init__(message)


@dataclass(frozen=True)
class PoolConfig:
    window_seconds: int = 86400
    max_requests: int | None = None
    max_amount: int | None = None


def load_quotas(config: dict) -> dict[str, PoolConfig]:
    spec = config.get("quotas", {})
    if not isinstance(spec, dict):
        raise ValueError("Expected [quotas] table")
    result = {}
    for key, item in spec.items():
        if not isinstance(item, dict) or item.keys() - {
                "window_seconds", "max_requests", "max_amount"}:
            raise ValueError(f"Invalid quota pool configuration for {key}")
        window = item.get("window_seconds", 86400)
        if type(window) is not int or not 1 <= window <= 31536000:
            raise ValueError(f"quotas.{key}.window_seconds must be a positive integer")
        max_requests = item.get("max_requests")
        if max_requests is not None and (type(max_requests) is not int or max_requests < 1):
            raise ValueError(f"quotas.{key}.max_requests must be a positive integer")
        max_amount = item.get("max_amount")
        if max_amount is not None and (type(max_amount) is not int or max_amount < 0):
            raise ValueError(f"quotas.{key}.max_amount must be a nonnegative integer")
        result[key] = PoolConfig(window, max_requests, max_amount)
    return result


def _ensure_pool(db, pool_key: str, now: float, spec: PoolConfig | None):
    row = db.execute("SELECT * FROM quota_pools WHERE pool_key=?", (pool_key,)).fetchone()
    window = spec.window_seconds if spec else 86400
    max_requests = spec.max_requests if spec else None
    max_amount = spec.max_amount if spec else None
    if row is None:
        db.execute("""INSERT INTO quota_pools(pool_key,window_seconds,max_requests,max_amount,
            window_start,reset_at,updated) VALUES (?,?,?,?,?,?,?)""",
                   (pool_key, window, max_requests, max_amount, now, now + window, now))
    else:
        db.execute("""UPDATE quota_pools SET window_seconds=?,max_requests=?,max_amount=?,
            updated=? WHERE pool_key=?""", (window, max_requests, max_amount, now, pool_key))
    return db.execute("SELECT * FROM quota_pools WHERE pool_key=?", (pool_key,)).fetchone()


def _roll_window(db, pool_key: str, row, now: float) -> None:
    window = row["window_seconds"]
    if row["reset_at"] is None or now >= row["reset_at"]:
        reset_at = now + window
        db.execute("""UPDATE quota_pools SET window_start=?,reset_at=?,used_requests=0,
            used_amount=0,updated=? WHERE pool_key=?""", (now, reset_at, now, pool_key))


def _cooldown_error(row, now: float) -> QuotaError | None:
    until = row["cooldown_until"]
    reason = row["cooldown_reason"]
    if until is None and reason:
        return QuotaError("cooling_manual", "Pool requires manual recovery")
    if until is not None and until > now:
        return QuotaError("cooling_down", "Pool is cooling down",
                          retry_after=max(1, int(until - now + 0.999)))
    return None


def _validate_approval(db, approval_id: int, candidate, amount: int, now: float, *,
                       run_id, step_id, plan_revision, input_digest, currency) -> int:
    row = db.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
    if row is None:
        raise QuotaError("approval_required", "Paid request requires an approval")
    if row["status"] != "approved":
        raise QuotaError("approval_required", "Approval is not in approved state")
    if now >= row["expires_at"]:
        db.execute("UPDATE approvals SET status='expired', decided_at=? WHERE id=?",
                   (now, approval_id))
        raise QuotaError("approval_expired", "Approval expired")
    if (row["candidate_alias"] != candidate.alias
            or row["candidate_fingerprint"] != candidate.fingerprint()):
        raise QuotaError("approval_mismatch", "Approval does not match candidate")
    columns = {r[1] for r in db.execute("PRAGMA table_info(approvals)")}
    if "amount_cap" in columns:
        cap = row["amount_cap"]
        if cap is not None and (amount > cap or (row["currency"] or currency) != currency):
            raise QuotaError("approval_amount", "Request exceeds approved amount cap")
        if row["run_id"] is not None and row["run_id"] != run_id:
            raise QuotaError("approval_mismatch", "Approval belongs to another run")
        if row["step_id"] is not None and row["step_id"] != step_id:
            raise QuotaError("approval_mismatch", "Approval belongs to another step")
        if row["plan_revision"] is not None and row["plan_revision"] != plan_revision:
            raise QuotaError("approval_mismatch", "Approval belongs to another plan revision")
        if row["input_digest"] is not None and row["input_digest"] != input_digest:
            raise QuotaError("approval_mismatch", "Approval input changed")
    cur = db.execute("""UPDATE approvals SET status='consumed', consumed_at=?
        WHERE id=? AND status='approved'""", (now, approval_id))
    if not cur.rowcount:
        raise QuotaError("approval_consumed", "Approval already consumed")
    return approval_id


def reserve(state, candidate, config: dict, *, now: float, run_id=None, task_id=None,
            step_id=None, plan_revision=None, input_digest=None, approval_id=None,
            amount: int | None = None, wire_api: str | None = None, stream: bool = False,
            idempotency_key: str | None = None) -> str:
    """Atomically validate limits/approval and reserve one outbound request."""
    db = state.db
    quotas = load_quotas(config)
    pool_key = candidate.pool_key
    spec = quotas.get(pool_key)
    pricing = getattr(candidate, "pricing", "unknown")
    if pricing == "unknown":
        raise QuotaError("unknown_cost", "Candidate cost is unknown; refusing automatic request")
    if pricing == "free":
        if amount not in (None, 0):
            raise QuotaError("invalid_amount", "Free candidate cannot reserve a paid amount")
        amount = 0
        currency = getattr(candidate, "currency", "USD")
    else:
        currency = getattr(candidate, "currency", "USD")
        minimum = max(0, getattr(candidate, "unit_price", 0))
        amount = minimum if amount is None else amount
        if amount < minimum:
            raise QuotaError("invalid_amount", "Reserved amount is below worst-case price")
        if approval_id is None:
            raise QuotaError("approval_required", "Paid request requires an approval")
    with state.write_transaction():
        row = _ensure_pool(db, pool_key, now, spec)
        cooldown = _cooldown_error(row, now)
        if cooldown is not None:
            raise cooldown
        _roll_window(db, pool_key, row, now)
        row = db.execute("SELECT * FROM quota_pools WHERE pool_key=?", (pool_key,)).fetchone()
        # Validate a paid approval before consuming quota or the one-time permit.
        approved_id = None
        if pricing == "paid":
            if approval_id is None:
                raise QuotaError("approval_required", "Paid request requires an approval")
            approval = db.execute("SELECT * FROM approvals WHERE id=?",
                                  (approval_id,)).fetchone()
            if approval is None:
                raise QuotaError("approval_required", "Paid request requires an approval")
            if approval["status"] != "approved":
                raise QuotaError("approval_required", "Approval is not in approved state")
            if now >= approval["expires_at"]:
                db.execute("UPDATE approvals SET status='expired', decided_at=? WHERE id=?",
                           (now, approval_id))
                raise QuotaError("approval_expired", "Approval expired")
            if (approval["candidate_alias"] != candidate.alias
                    or approval["candidate_fingerprint"] != candidate.fingerprint()):
                raise QuotaError("approval_mismatch", "Approval does not match candidate")
            columns = {r[1] for r in db.execute("PRAGMA table_info(approvals)")}
            if "amount_cap" in columns:
                cap = approval["amount_cap"]
                if cap is not None and (amount > cap or (approval["currency"] or currency) != currency):
                    raise QuotaError("approval_amount", "Request exceeds approved amount cap")
                if approval["run_id"] is not None and approval["run_id"] != run_id:
                    raise QuotaError("approval_mismatch", "Approval belongs to another run")
                if approval["step_id"] is not None and approval["step_id"] != step_id:
                    raise QuotaError("approval_mismatch", "Approval belongs to another step")
                if approval["plan_revision"] is not None and approval["plan_revision"] != plan_revision:
                    raise QuotaError("approval_mismatch", "Approval belongs to another plan revision")
                if approval["input_digest"] is not None and approval["input_digest"] != input_digest:
                    raise QuotaError("approval_mismatch", "Approval input changed")
            approved_id = approval_id
        if row["max_requests"] is not None and (
                row["used_requests"] + row["reserved_requests"] + 1 > row["max_requests"]):
            raise QuotaError("pool_exhausted", "Pool request window is exhausted")
        if row["max_amount"] is not None and pricing == "paid" and (
                row["used_amount"] + row["reserved_amount"] + amount > row["max_amount"]):
            raise QuotaError("pool_amount_exhausted", "Pool amount limit is exhausted")
        consumed_approval = None
        if approved_id is not None:
            cur = db.execute("""UPDATE approvals SET status='consumed', consumed_at=?
                WHERE id=? AND status='approved'""", (now, approved_id))
            if not cur.rowcount:
                raise QuotaError("approval_consumed", "Approval already consumed")
            consumed_approval = approved_id
        # Global daily attempt gate applies to every model request, free or paid.
        policy = load_policy(config)
        state.policy.configure(policy, now)
        if state.policy.reasons(now):
            raise QuotaError("daily_budget", "Daily call budget or policy gate reached")
        day = utc_day(now)
        state.policy.charge_day(day)
        request_id = "req_" + uuid.uuid4().hex
        db.execute("""INSERT INTO transport_requests
            (request_id,task_id,run_id,step_id,candidate_alias,provider,model,pool_key,
             wire_api,stream,idempotency_key,phase,reserved_amount,currency,approval_id,
             created,updated)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,'reserved',?,?,?,?,?)""", (
            request_id, task_id, run_id, step_id, candidate.alias, candidate.provider,
            candidate.model, pool_key, wire_api or (candidate.provider_config.wire_api
                                                    if candidate.provider_config else "responses"),
            1 if stream else 0, idempotency_key or request_id, amount, currency,
            consumed_approval, now, now))
        db.execute("""UPDATE quota_pools SET reserved_requests=reserved_requests+1,
            reserved_amount=reserved_amount+?,updated=? WHERE pool_key=?""",
                   (amount, now, pool_key))
    return request_id


def mark_sending(state, request_id: str, now: float) -> bool:
    cur = state.db.execute("""UPDATE transport_requests SET phase='sending',updated=?
        WHERE request_id=? AND phase='reserved'""", (now, request_id))
    return bool(cur.rowcount)


def settle_success(state, request_id: str, *, usage_amount: int | None = None,
                   response_id: str | None = None, provider_receipt: str | None = None,
                   now: float | None = None) -> dict:
    now = time.time() if now is None else now
    db = state.db
    with state.write_transaction():
        row = db.execute("SELECT * FROM transport_requests WHERE request_id=?",
                         (request_id,)).fetchone()
        if row is None:
            raise QuotaError("unknown_request", "Request record missing")
        if row["phase"] == "settled":
            return dict(row)
        if row["phase"] == "conflict":
            return dict(row)
        reserved = row["reserved_amount"]
        if row["phase"] == "unknown":
            # Already released? Unknown keeps reservation until reconciliation.
            pass
        if reserved > 0 and usage_amount is None:
            # Missing usage: keep the reservation and mark usage unknown.
            db.execute("""UPDATE transport_requests SET phase='unknown',status='success',
                error_code='usage_unknown',response_id=?,provider_receipt=?,updated=?
                WHERE request_id=?""", (response_id, provider_receipt, now, request_id))
            return dict(db.execute("SELECT * FROM transport_requests WHERE request_id=?",
                                   (request_id,)).fetchone())
        settled = 0 if usage_amount is None else usage_amount
        if settled > reserved:
            db.execute("""UPDATE transport_requests SET phase='conflict',status='success',
                error_code='usage_exceeds_reservation',response_id=?,provider_receipt=?,
                updated=? WHERE request_id=?""", (response_id, provider_receipt, now, request_id))
            db.execute("""INSERT INTO quota_alerts(pool_key,request_id,reason,created)
                VALUES (?,?,?,?)""", (row["pool_key"], request_id,
                                      "usage_exceeds_reservation", now))
            return dict(db.execute("SELECT * FROM transport_requests WHERE request_id=?",
                                   (request_id,)).fetchone())
        db.execute("""UPDATE transport_requests SET phase='settled',status='success',
            settled_amount=?,response_id=?,provider_receipt=?,updated=?
            WHERE request_id=?""", (settled, response_id, provider_receipt, now, request_id))
        db.execute("""UPDATE quota_pools SET reserved_requests=max(0,reserved_requests-1),
            reserved_amount=max(0,reserved_amount-?),used_requests=used_requests+1,
            used_amount=used_amount+?,updated=? WHERE pool_key=?""",
                   (reserved, settled, now, row["pool_key"]))
    return dict(db.execute("SELECT * FROM transport_requests WHERE request_id=?",
                           (request_id,)).fetchone())


def settle_failure(state, request_id: str, code: str, *, billed_unknown: bool = False,
                   retry_after: int | None = None, trusted_switch: bool = False,
                   provider_receipt: str | None = None, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    db = state.db
    with state.write_transaction():
        row = db.execute("SELECT * FROM transport_requests WHERE request_id=?",
                         (request_id,)).fetchone()
        if row is None:
            raise QuotaError("unknown_request", "Request record missing")
        if row["phase"] in ("settled", "conflict", "unknown"):
            return dict(row)
        reserved = row["reserved_amount"]
        pool_key = row["pool_key"] or _resolve_pool_key(state, row)
        if billed_unknown:
            db.execute("""UPDATE transport_requests SET phase='unknown',status='unknown',
                error_code=?,provider_receipt=?,updated=? WHERE request_id=?""", (code, provider_receipt, now, request_id))
            return dict(db.execute("SELECT * FROM transport_requests WHERE request_id=?",
                                   (request_id,)).fetchone())
        db.execute("""UPDATE transport_requests SET phase='failed',status='failed',
            error_code=?,settled_amount=0,provider_receipt=?,updated=? WHERE request_id=?""", (code, provider_receipt, now, request_id))
        db.execute("""UPDATE quota_pools SET reserved_requests=max(0,reserved_requests-1),
            reserved_amount=max(0,reserved_amount-?),used_requests=used_requests+1,
            updated=? WHERE pool_key=?""", (reserved, now, pool_key))
        if trusted_switch:
            if code == "quota" and retry_after is None:
                db.execute("""UPDATE quota_pools SET cooldown_until=NULL,cooldown_reason='quota',
                    updated=? WHERE pool_key=?""", (now, pool_key))
            else:
                delay = retry_after if retry_after is not None else 60
                db.execute("""UPDATE quota_pools SET cooldown_until=?,cooldown_reason=?,
                    updated=? WHERE pool_key=?""", (now + delay, code, now, pool_key))
    return dict(db.execute("SELECT * FROM transport_requests WHERE request_id=?",
                           (request_id,)).fetchone())


def _resolve_pool_key(state, request_row) -> str:
    return request_row["pool_key"] or (request_row["provider"] + ":" + request_row["candidate_alias"])


def recover_inflight(state, now: float | None = None) -> int:
    """After a restart, uncertain in-flight requests keep reservations for review."""
    now = time.time() if now is None else now
    with state.write_transaction():
        if state.role is None:
            rows = state.db.execute("SELECT request_id FROM transport_requests WHERE phase IN ('reserved','sending')").fetchall()
        else:
            rows = state.db.execute("""SELECT r.request_id FROM transport_requests r LEFT JOIN runs n ON n.id=r.run_id
                JOIN tasks t ON t.id=COALESCE(r.task_id,n.task_id) WHERE r.phase IN ('reserved','sending') AND t.queue_role=?""", (state.role,)).fetchall()
        for row in rows:
            state.db.execute("""UPDATE transport_requests SET phase='unknown',status='unknown',
                error_code='interrupted',updated=? WHERE request_id=?""", (now, row["request_id"]))
        return len(rows)


def reconcile(state, request_id: str, *, billed_amount: int | None = None,
              now: float | None = None) -> dict:
    now = time.time() if now is None else now
    db = state.db
    with state.write_transaction():
        row = db.execute("SELECT * FROM transport_requests WHERE request_id=?",
                         (request_id,)).fetchone()
        if row is None:
            raise QuotaError("unknown_request", "Request record missing")
        if row["phase"] == "settled":
            if billed_amount is not None and billed_amount != row["settled_amount"]:
                db.execute("""INSERT INTO quota_alerts(pool_key,request_id,reason,created)
                    VALUES (?,?,?,?)""", (row["pool_key"], request_id, "duplicate_conflicting_bill", now))
            return dict(row)
        if row["phase"] != "unknown":
            return dict(row)
        if billed_amount is None:
            return dict(row)
        pool_key = _resolve_pool_key(state, row)
        reserved = row["reserved_amount"]
        db.execute("""UPDATE quota_pools SET reserved_requests=max(0,reserved_requests-1),
            reserved_amount=max(0,reserved_amount-?),used_amount=used_amount+?,
            used_requests=used_requests+1,updated=? WHERE pool_key=?""",
                   (reserved, billed_amount, now, pool_key))
        db.execute("""UPDATE transport_requests SET phase='settled',status='success',
            settled_amount=?,error_code=NULL,updated=? WHERE request_id=?""",
                   (billed_amount, now, request_id))
    return dict(db.execute("SELECT * FROM transport_requests WHERE request_id=?",
                           (request_id,)).fetchone())


def record_balance(state, pool_key: str, amount: int | None, unit: str | None,
                   source: str | None, *, sampled_at: float | None, expires_at: float | None,
                   now: float | None = None) -> None:
    now = time.time() if now is None else now
    with state.write_transaction():
        _ensure_pool(state.db, pool_key, now, None)
        # A late/older sample must not overwrite a newer observation.
        row = state.db.execute("SELECT sampled_at FROM quota_pools WHERE pool_key=?",
                               (pool_key,)).fetchone()
        if row["sampled_at"] is not None and sampled_at is not None and sampled_at < row["sampled_at"]:
            return
        state.db.execute("""UPDATE quota_pools SET balance_amount=?,balance_unit=?,
            balance_source=?,sampled_at=?,balance_expires_at=?,updated=? WHERE pool_key=?""",
                         (amount, unit, source, sampled_at, expires_at, now, pool_key))


def set_cooldown(state, pool_key: str, until: float | None, reason: str,
                 now: float | None = None) -> None:
    now = time.time() if now is None else now
    with state.write_transaction():
        _ensure_pool(state.db, pool_key, now, None)
        state.db.execute("""UPDATE quota_pools SET cooldown_until=?,cooldown_reason=?,
            updated=? WHERE pool_key=?""", (until, reason, now, pool_key))


def clear_cooldown(state, pool_key: str) -> None:
    with state.write_transaction():
        state.db.execute("""UPDATE quota_pools SET cooldown_until=NULL,cooldown_reason=NULL
            WHERE pool_key=?""", (pool_key,))


def pool_snapshot(db, pool_key: str, now: float) -> dict:
    row = db.execute("SELECT * FROM quota_pools WHERE pool_key=?", (pool_key,)).fetchone()
    if row is None:
        return {"pool_key": pool_key, "known": False, "balance_known": False,
                "balance": None, "cooldown": None}
    row = dict(row)
    fresh = (row["sampled_at"] is not None
             and (row["balance_expires_at"] is None or now <= row["balance_expires_at"]))
    cooldown = None
    if row["cooldown_until"] is None and row["cooldown_reason"]:
        cooldown = {"until": None, "reason": row["cooldown_reason"], "manual": True}
    elif row["cooldown_until"] is not None and row["cooldown_until"] > now:
        cooldown = {"until": row["cooldown_until"], "reason": row["cooldown_reason"],
                    "manual": False}
    return {
        "pool_key": pool_key, "known": True,
        "window_seconds": row["window_seconds"], "reset_at": row["reset_at"],
        "max_requests": row["max_requests"], "max_amount": row["max_amount"],
        "used_requests": row["used_requests"], "reserved_requests": row["reserved_requests"],
        "used_amount": row["used_amount"], "reserved_amount": row["reserved_amount"],
        "balance": row["balance_amount"] if fresh else None,
        "balance_unit": row["balance_unit"] if fresh else None,
        "balance_source": row["balance_source"] if fresh else None,
        "balance_sampled_at": row["sampled_at"],
        "balance_known": bool(fresh), "cooldown": cooldown,
    }
