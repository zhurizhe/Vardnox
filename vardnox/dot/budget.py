"""One short-transaction gate for both Dot roles and historical chat charges."""

import time

from ..core.policy import Policy, load_policy, utc_day
from ..editions.app_server import NativeError
from .management import shared_used


def reserve(state, config, *, inbox_id=None, task_id=None, run_id=None, role=None):
    """Charge one model attempt to the role ledger under the shared daily cap."""
    if (inbox_id is None) == (task_id is None):
        raise ValueError("One attempt binding required")
    if role is None:
        role = 'chat' if inbox_id is not None else 'research'
    if role not in ('chat', 'research', 'development'):
        raise ValueError('invalid_role')
    if (role == 'chat') != (inbox_id is not None):
        raise ValueError('Role binding mismatch')
    with state.write_transaction():
        now = time.time()
        settings = load_policy(config)
        policy = Policy(state.db, role)
        policy.configure(settings, now)
        day = utc_day(now)
        if (policy.reasons(now)
                or shared_used(state.db, now) >= settings.daily_call_limit):
            raise NativeError("policy_blocked")
        if inbox_id is not None:
            ident = state.db.execute("INSERT INTO dot_attempts(inbox_id,day,charged_at) VALUES(?,?,?)",
                                     (inbox_id, day, now)).lastrowid
        else:
            if state.db.execute("""SELECT 1 FROM call_attempts WHERE task_id=? AND run_id IS ?
                AND outcome='started'""", (task_id, run_id)).fetchone():
                raise NativeError("needs_review")
            number = state.db.execute("SELECT count(*) FROM call_attempts WHERE task_id=?",
                                      (task_id,)).fetchone()[0] + 1
            ident = state.db.execute("""INSERT INTO call_attempts(task_id,run_id,day,charged_at,attempt_no,outcome)
                VALUES(?,?,?,?,?,'started')""", (task_id, run_id, day, now, number)).lastrowid
        policy.charge_day(day)
        policy.enforce(now)
        return ident
