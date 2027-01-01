"""One short-transaction gate for both Dot roles and historical chat charges."""

import time

from ..core.policy import Policy, load_policy, utc_day
from ..editions.app_server import NativeError


def reserve(state, config, *, inbox_id=None, task_id=None):
    if (inbox_id is None) == (task_id is None):
        raise ValueError("One attempt binding required")
    with state.write_transaction():
        now = time.time()
        policy = Policy(state.db)
        settings = load_policy(config)
        policy.configure(settings, now)
        day = utc_day(now)
        if (policy.reasons(now)
                or policy.used(day) + Policy(state.db, "chat").used(day) >= settings.daily_call_limit):
            raise NativeError("policy_blocked")
        if inbox_id is not None:
            ident = state.db.execute("INSERT INTO dot_attempts(inbox_id,day,charged_at) VALUES(?,?,?)",
                                     (inbox_id, day, now)).lastrowid
        else:
            if state.db.execute("SELECT 1 FROM call_attempts WHERE task_id=?", (task_id,)).fetchone():
                raise NativeError("needs_review")
            ident = state.db.execute("""INSERT INTO call_attempts(task_id,day,charged_at,attempt_no,outcome)
                VALUES(?,?,?,1,'started')""", (task_id, day, now)).lastrowid
        policy.charge_day(day)
        policy.enforce(now)
        return ident
