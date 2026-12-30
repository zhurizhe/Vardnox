"""Run one claimed task. Never replay an uncertain or failed invocation."""

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from . import service_state
from .browser import load_browser_config
from .conversation import build_history, load_conversation_config
from .errors import PageUnavailable, TaskFailure
from .governance import bound_timeout, compose, compose_browser, compose_web, read_config
from .models import load_models_config, select_candidate
from .policy import load_policy
from .state import State


class Harness(Protocol):
    def check(self) -> str: ...
    def run(self, prompt: str, workspace: Path, timeout: int, *,
            lock_fd: int, home: Path) -> str: ...


HarnessLoader = Callable[[dict], Harness]


def _job_field(job, name, default=None):
    try:
        keys = job.keys()
    except AttributeError:
        return default
    return job[name] if name in keys else default


def _context_scope(restricted: bool, has_history: bool = False) -> str:
    if restricted:
        return "宪法、本次任务文本、已核验网页内容；不含身份、个人资料、目标与长期记忆"
    if has_history:
        return "宪法、身份、用户资料、目标、长期记忆、对话历史与本次任务文本"
    return "宪法、身份、用户资料、目标、长期记忆与本次任务文本"


def _pause_reason(catalog, data_class: str, cooldowns: dict, now: float,
                  last_failure: TaskFailure | None) -> str:
    """Why no automatic candidate could be used for the paid-fallback request."""
    if last_failure is not None:
        return last_failure.code
    auto = [c for c in catalog.candidates if c.enabled and c.permission == "auto"]
    allowed = [c for c in auto if c.allows(data_class)]
    if not auto:
        return "no_auto_candidate"
    if not allowed:
        return "data_class_not_allowed"
    with_credential = [c for c in allowed if c.credential_present]
    if not with_credential:
        return "missing_credential"
    if all(cooldowns.get(c.pool_key, 0) > now for c in with_credential):
        return "cooling_down"
    return "unavailable"


def _slack_binding_changed(state: State, task_id: int, config: dict) -> bool:
    """True when a Slack task's owner/app/workspace binding no longer matches config."""
    try:
        row = state.db.execute("""SELECT app_id,team_id,user_id FROM slack_messages
            WHERE task_id=?""", (task_id,)).fetchone()
    except sqlite3.OperationalError:
        return False
    if row is None:
        return False
    from ..slack import load_slack_config
    try:
        slack_cfg = load_slack_config(config)
    except ValueError:
        return True
    if slack_cfg is None:
        return True
    return (row["app_id"], row["team_id"], row["user_id"]) != (
        slack_cfg.app_id, slack_cfg.team_id, slack_cfg.user_id)


def _cancel_config_changed(state: State, task_id: int, approval_id: int, now: float) -> None:
    state.db.execute("UPDATE approvals SET status='config_changed', decided_at=? WHERE id=?",
                     (now, approval_id))
    state.finish(task_id, "cancelled", error="Paid candidate configuration changed.",
                 error_code="approval_config_changed")


def _is_switchable(failure: TaskFailure) -> bool:
    # Only a provider-confirmed quota exhaustion or HTTP 429 may switch endpoints.
    return failure.code in ("quota", "rate_limit")


def execute(home: Path, state: State, harness: Harness, job, timeout: int, *,
            lock_fd: int, config: dict, browser_binding=None) -> bool:
    """Run one claimed task.

    ``browser_binding`` is (url, origin) when the worker already verified that
    this task is an authorised Slack DM browsing request. The binding is
    re-checked inside each attempt's reservation transaction so a revocation
    that lands while the model is starting cannot be used.

    A legacy home without [models] keeps the original single-attempt behaviour.
    A home with [models] may try several ordered candidates for the same task,
    each at most once, charging each attempt and recording it separately.
    """
    restricted = browser_binding is not None
    web = isinstance(browser_binding, dict)
    task_id = job["id"]
    data_class = _job_field(job, "data_class", "personal") or "personal"
    try:
        try:
            conv_config = load_conversation_config(read_config(home))
            slack_cfg = config.get("slack") if isinstance(config, dict) else None
            channel_results = (bool(slack_cfg.get("channel_results", False))
                               if isinstance(slack_cfg, dict) else False)
            history = build_history(state, task_id, public_only=restricted,
                                    config=conv_config, channel_results=channel_results)
            if web:
                prompt = compose_web(home, job["task"], browser_binding.get("query", ""),
                                     browser_binding.get("seed_url"), history)
            elif restricted:
                prompt = compose_browser(home, job["task"], browser_binding[0], history)
            else:
                prompt = compose(home, job["task"], history)
        except (ValueError, OSError):
            failure = TaskFailure("context", "Constitution or task context unavailable.")
            state.finish(task_id, "failed", error=failure.message, error_code=failure.code)
            raise failure from None
        if web:
            task_binding = {"mode": "public_web", "query": browser_binding.get("query", ""),
                            "seed_url": browser_binding.get("seed_url"),
                            "progress": state.load_browser_progress(task_id)}
        elif restricted:
            task_binding = {"url": browser_binding[0], "origin": browser_binding[1]}
        else:
            task_binding = None
        started = _job_field(job, "started") or time.time()
        # Candidates already charged for this task (including before a paid
        # approval pause) are never tried a second time.
        tried: set[str] = {row["alias"] for row in state.attempt_records(task_id)
                           if row.get("alias")}
        last_failure: TaskFailure | None = None
        while True:
            catalog = load_models_config(read_config(home))
            if catalog.legacy:
                # A task paused for a paid fallback under [models] must not be
                # silently downgraded to the legacy single interface when the
                # [models] table is removed while it waits.
                stale = state.approval_for_task(task_id, statuses=("pending", "approved"))
                if stale is not None:
                    with state.write_transaction():
                        _cancel_config_changed(state, task_id, stale["id"], time.time())
                    return True
                return _execute_legacy(home, state, harness, job, timeout, lock_fd=lock_fd,
                                       config=config, prompt=prompt, restricted=restricted,
                                       browser_binding=browser_binding, task_binding=task_binding,
                                       web=web)
            state.approval_timeout = catalog.approval_timeout_seconds
            prepared = _prepare_attempt(
                home, state, job, timeout, config=config, restricted=restricted, web=web,
                browser_binding=browser_binding, catalog=catalog, data_class=data_class,
                tried=tried, started=started, last_failure=last_failure,
                has_history=bool(history),
                progress=(task_binding.get("progress") if web and task_binding else None))
            if prepared is False:
                return False  # policy gate requeued the untouched task
            if prepared is True:
                return True  # paused for approval, cancelled, or finished with no candidate
            if isinstance(prepared, tuple) and len(prepared) == 2 and prepared[0] == "_raise":
                raise prepared[1]
            candidate, attempt_id, call_timeout, task_binding = prepared
            try:
                if restricted:
                    result = harness.run(prompt, home / "workspaces", call_timeout,
                                         lock_fd=lock_fd, home=home,
                                         browser_task=task_binding, candidate=candidate)
                else:
                    result = harness.run(prompt, home / "workspaces", call_timeout,
                                         lock_fd=lock_fd, home=home, candidate=candidate)
            except KeyboardInterrupt:
                if web and task_binding is not None:
                    state.save_browser_progress(task_id, task_binding.get("progress"))
                with state.write_transaction():
                    state.policy.finish_attempt(attempt_id, "interrupted", "interrupted", time.time())
                state.finish(task_id, "interrupted", error="Stopped by operator",
                             error_code="interrupted")
                raise
            except PageUnavailable as exc:
                if web and task_binding is not None:
                    state.save_browser_progress(task_id, task_binding.get("progress"))
                with state.write_transaction():
                    state.policy.finish_attempt(attempt_id, "page_unavailable", exc.code, time.time())
                state.finish(task_id, "cancelled", error="Page could not be read.",
                             error_code=exc.code, browser_outcome="unavailable",
                             browser_reason=exc.code)
                return True
            except Exception as exc:
                if web and task_binding is not None:
                    state.save_browser_progress(task_id, task_binding.get("progress"))
                failure = _classify_failure(exc)
                now = time.time()
                with state.write_transaction():
                    state.policy.finish_attempt(attempt_id, "failed", failure.code, now)
                    if _is_switchable(failure):
                        retry_after = failure.retry_after
                        if failure.code == "quota" and retry_after is None:
                            # Quota exhaustion without a known reset time needs manual recovery.
                            state.policy.set_cooldown(candidate.pool_key, None, "quota", now)
                        else:
                            delay = retry_after or catalog.rate_limit_cooldown_seconds
                            state.policy.set_cooldown(candidate.pool_key, now + delay,
                                                      failure.code, now)
                if _is_switchable(failure):
                    tried.add(candidate.alias)
                    last_failure = failure
                    # The next loop iteration selects the next candidate, pauses
                    # for paid approval, or finishes with an explicit reason.
                    continue
                state.finish(task_id, "failed", error=failure.message, error_code=failure.code)
                if isinstance(exc, TaskFailure):
                    raise
                raise failure from None
            # Success: verify the worker-produced record before persisting anything.
            if web:
                if task_binding is not None:
                    state.save_browser_progress(task_id, task_binding.get("progress"))
                record = task_binding.get("record") if task_binding else None
                if not isinstance(record, dict) or not record.get("ok"):
                    failure = TaskFailure("browser_no_read", "No trusted public-web record for this task.")
                    with state.write_transaction():
                        state.policy.finish_attempt(attempt_id, "failed", failure.code, time.time())
                    state.finish(task_id, "failed", error=failure.message, error_code=failure.code)
                    raise failure
                if (record.get("category") != "web"
                        or not task_binding.get("record_token")
                        or record.get("token") != task_binding.get("record_token")):
                    failure = TaskFailure("browser_record",
                                          "The reading credential did not match this invocation.")
                    with state.write_transaction():
                        state.policy.finish_attempt(attempt_id, "failed", failure.code, time.time())
                    state.finish(task_id, "failed", error=failure.message, error_code=failure.code)
                    raise failure
                with state.write_transaction():
                    now = time.time()
                    state.policy.finish_attempt(attempt_id, "succeeded", None, now)
                    state.policy.clear_cooldown(candidate.pool_key)
                    state.finish(task_id, "succeeded", result=result, browser_outcome="read",
                                 browser_record=record)
                return True
            if restricted:
                record = task_binding.get("record")
                if not isinstance(record, dict) or not record.get("ok"):
                    failure = TaskFailure("browser_no_read", "No trusted page read record for this task.")
                    with state.write_transaction():
                        state.policy.finish_attempt(attempt_id, "failed", failure.code, time.time())
                    state.finish(task_id, "failed", error=failure.message, error_code=failure.code)
                    raise failure
                if (record.get("origin") != browser_binding[1]
                        or record.get("category") != "read"
                        or not task_binding.get("record_token")
                        or record.get("token") != task_binding.get("record_token")):
                    failure = TaskFailure("browser_record",
                                          "The reading credential did not match this invocation.")
                    with state.write_transaction():
                        state.policy.finish_attempt(attempt_id, "failed", failure.code, time.time())
                    state.finish(task_id, "failed", error=failure.message, error_code=failure.code)
                    raise failure
                with state.write_transaction():
                    now = time.time()
                    state.policy.finish_attempt(attempt_id, "succeeded", None, now)
                    state.policy.clear_cooldown(candidate.pool_key)
                    state.finish(task_id, "succeeded", result=result, browser_outcome="read",
                                 browser_record=record)
                return True
            with state.write_transaction():
                now = time.time()
                state.policy.finish_attempt(attempt_id, "succeeded", None, now)
                state.policy.clear_cooldown(candidate.pool_key)
                state.finish(task_id, "succeeded", result=result)
            return True
    except TaskFailure:
        raise


def _classify_failure(exc: Exception) -> TaskFailure:
    if isinstance(exc, TaskFailure):
        return exc
    if isinstance(exc, (OSError, sqlite3.Error)):
        return TaskFailure("local_io", "Local harness I/O failed.")
    return TaskFailure("unknown", "Unexpected task execution failure.")


def _prepare_attempt(home, state, job, timeout, *, config, restricted, web, browser_binding,
                     catalog, data_class, tried, started, last_failure, progress=None,
                     has_history=False):
    """Atomically validate gates, choose a candidate, charge and record one attempt.

    Returns False when policy requeued the untouched task, True when the task
    was paused/cancelled/finished without invoking a harness, or
    (candidate, attempt_id, call_timeout, task_binding) when ready to run.
    """
    task_id = job["id"]
    now = time.time()
    deadline = started + (catalog.task_timeout_seconds or timeout)
    with state.write_transaction():
        current = read_config(home)
        timeout = bound_timeout(current, config.get("harness"), config.get("browser"))
        latest_catalog = load_models_config(current)
        if latest_catalog.legacy:
            stale = state.approval_for_task(task_id, statuses=("pending", "approved"))
            if stale is not None:
                _cancel_config_changed(state, task_id, stale["id"], now)
                return True
            raise RuntimeError("Model configuration changed. Restart the worker.")
        if _slack_binding_changed(state, task_id, current):
            # The owner, app or workspace changed while this task was in
            # flight: no further candidate may receive its context.
            failure = TaskFailure("all_unavailable",
                                  "Slack binding changed; no candidate may receive this task.")
            state.finish(task_id, "failed", error=failure.message, error_code=failure.code)
            return ("_raise", failure)
        if restricted:
            current_binding = (state.web_binding(task_id, current) if web
                               else state.browser_binding(task_id, current))
            if current_binding != browser_binding:
                state.finish(task_id, "cancelled", error="Browsing authorization changed.",
                             error_code="browser_denied", browser_outcome="denied",
                             browser_reason="authorization_changed")
                return True
        settings = load_policy(current)
        state.policy.configure(settings, now)
        if state.policy.reasons(now):
            if tried:
                state.finish(task_id, "failed", error="Daily call budget or policy gate reached.",
                             error_code="daily_budget")
                return ("_raise", TaskFailure("daily_budget", "Daily call budget or policy gate reached."))
            state.db.execute("UPDATE tasks SET status='queued',started=NULL WHERE id=?", (task_id,))
            return False
        remaining = deadline - now
        if remaining <= 0:
            state.finish(task_id, "failed", error="Task time limit reached.",
                         error_code="timeout")
            return True
        cooldowns = state.policy.cooldowns(now)
        approval = None
        allow_paid = False
        paid_alias = None
        if not tried:
            approval = state.approval_for_task(task_id, statuses=("pending", "approved"))
        else:
            approval = state.approval_for_task(task_id, statuses=("pending", "approved"))
        if approval is not None:
            if approval["status"] == "pending":
                if now >= approval["expires_at"]:
                    state.db.execute("""UPDATE approvals SET status='expired', decided_at=?
                        WHERE id=?""", (now, approval["id"]))
                    state.finish(task_id, "cancelled", error="Paid approval expired.",
                                 error_code="approval_expired")
                    return True
                # Waiting for the user's decision: do not call any endpoint.
                state.db.execute("UPDATE tasks SET status='awaiting_approval', started=NULL WHERE id=?",
                                 (task_id,))
                return True
            # Approved: verify it still binds this task and the current candidate config.
            if now >= approval["expires_at"]:
                state.db.execute("""UPDATE approvals SET status='expired', decided_at=?
                    WHERE id=?""", (now, approval["id"]))
                state.finish(task_id, "cancelled", error="Paid approval expired.",
                             error_code="approval_expired")
                return True
            paid = latest_catalog.by_alias(approval["candidate_alias"])
            if (paid is None or paid.permission != "paid" or not paid.enabled
                    or not paid.credential_present or not paid.allows(data_class)
                    or paid.fingerprint() != approval["candidate_fingerprint"]):
                state.db.execute("""UPDATE approvals SET status='config_changed', decided_at=?
                    WHERE id=?""", (now, approval["id"]))
                state.finish(task_id, "cancelled", error="Paid candidate configuration changed.",
                             error_code="approval_config_changed")
                return True
            if cooldowns.get(paid.pool_key, 0) > now:
                failure = TaskFailure("all_unavailable", "Paid candidate is cooling down.")
                state.finish(task_id, "failed", error=failure.message, error_code=failure.code)
                return ("_raise", failure)
            allow_paid = True
            paid_alias = paid.alias
        candidate = select_candidate(latest_catalog, data_class, tried, cooldowns, now,
                                     allow_paid=allow_paid, paid_alias=paid_alias)
        if candidate is None:
            # No automatic candidate left. Offer the next usable paid fallback
            # (never a candidate already tried for this task, nor one cooling
            # down) once; otherwise finish with an explicit reason.
            paid_candidates = [c for c in latest_catalog.paid_candidates(data_class)
                               if c.alias not in tried and cooldowns.get(c.pool_key, 0) <= now]
            if paid_candidates and approval is None:
                state.approval_timeout = latest_catalog.approval_timeout_seconds
                state.pause_for_approval(task_id, candidate=paid_candidates[0],
                                         reason=_pause_reason(latest_catalog, data_class,
                                                              cooldowns, now, last_failure),
                                         context_scope=_context_scope(restricted, has_history),
                                         now=now)
                return True
            failure = TaskFailure("all_unavailable", "All model candidates are unavailable.")
            state.finish(task_id, "failed", error=failure.message, error_code=failure.code)
            return ("_raise", failure)
        attempt_id = state.policy.reserve_for_candidate(task_id, now, candidate.alias, candidate.model)
        if attempt_id is False:
            # Policy changed between checks; transaction already requeued the task.
            return False
        if candidate.permission == "paid":
            if approval is None or approval["candidate_alias"] != candidate.alias:
                raise RuntimeError("Paid candidate has no matching approval")
            if not state.consume_approval(approval["id"], now):
                raise RuntimeError("Paid approval was already consumed")
        state.db.execute("UPDATE tasks SET status='running' WHERE id=?", (task_id,))
        service_state.update_progress(state.db, task_id, "执行中 · 已开始模型调用", now=now)
        call_timeout = max(1, int(min(timeout, remaining)))
        if web:
            task_binding = {"mode": "public_web", "query": browser_binding.get("query", ""),
                            "seed_url": browser_binding.get("seed_url"),
                            "progress": progress}
        elif restricted:
            task_binding = {"url": browser_binding[0], "origin": browser_binding[1]}
        else:
            task_binding = None
        return candidate, attempt_id, call_timeout, task_binding


def _execute_legacy(home, state, harness, job, timeout, *, lock_fd, config, prompt,
                    restricted, browser_binding, task_binding, web=False) -> bool:
    """Original single-candidate path, kept byte-for-byte in behaviour."""
    task_id = job["id"]
    try:
        with state.write_transaction():
            current = read_config(home)
            timeout = bound_timeout(current, config.get("harness"), config.get("browser"))
            if restricted:
                current_binding = (state.web_binding(task_id, current) if web
                                   else state.browser_binding(task_id, current))
                if current_binding != browser_binding:
                    state.finish(task_id, "cancelled", error="Browsing authorization changed.",
                                 error_code="browser_denied", browser_outcome="denied",
                                 browser_reason="authorization_changed")
                    return True
            allowed = state.reserve_attempt(task_id, load_policy(current))
        if not allowed:
            return False
        service_state.update_progress(state.db, task_id, "执行中 · 已开始模型调用")
        if restricted:
            result = harness.run(prompt, home / "workspaces", timeout,
                                 lock_fd=lock_fd, home=home, browser_task=task_binding)
            if web:
                state.save_browser_progress(task_id, task_binding.get("progress"))
            record = task_binding.get("record")
            if not isinstance(record, dict) or not record.get("ok"):
                raise TaskFailure("browser_no_read", "No trusted page read record for this task.")
            if web:
                valid = (record.get("category") == "web"
                         and task_binding.get("record_token")
                         and record.get("token") == task_binding.get("record_token"))
            else:
                valid = (record.get("origin") == browser_binding[1]
                         and record.get("category") == "read"
                         and task_binding.get("record_token")
                         and record.get("token") == task_binding.get("record_token"))
            if not valid:
                raise TaskFailure("browser_record", "The reading credential did not match this invocation.")
            state.finish(task_id, "succeeded", result=result, browser_outcome="read",
                         browser_record=record)
            return True
        result = harness.run(prompt, home / "workspaces", timeout, lock_fd=lock_fd, home=home)
    except KeyboardInterrupt:
        state.finish(task_id, "interrupted", error="Stopped by operator", error_code="interrupted")
        raise
    except PageUnavailable as exc:
        if web and task_binding is not None:
            state.save_browser_progress(task_id, task_binding.get("progress"))
        state.finish(task_id, "cancelled", error="Page could not be read.",
                     error_code=exc.code, browser_outcome="unavailable", browser_reason=exc.code)
        return True
    except Exception as exc:
        if web and task_binding is not None:
            state.save_browser_progress(task_id, task_binding.get("progress"))
        failure = _classify_failure(exc)
        state.finish(task_id, "failed", error=failure.message, error_code=failure.code)
        if isinstance(exc, TaskFailure):
            raise
        raise failure from None
    state.finish(task_id, "succeeded", result=result)
    return True
