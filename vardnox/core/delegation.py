"""General autonomous execution: goals, plans, runs, saved plans and rules.

A delegation run is carried by an ordinary task row (tasks.run_id) so the
existing single worker, queue, policy gates and Slack delivery remain the only
execution path. The model only proposes structured plans; the trusted
executor validates plans, enforces budgets and permissions, runs deterministic
capabilities and persists evidence for every step.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import capabilities, quota, transport
from .errors import TaskFailure
from .governance import read_config
from .models import ModelConfigError, load_models_config
from .schedule import CronError, parse_cron, validate_every

MAX_RETRIES = 3
DEFAULT_RETRY_DELAYS = (30, 60)


class DelegationError(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


@dataclass(frozen=True)
class DelegationConfig:
    enabled: bool = False
    allowed_roots: tuple[str, ...] = ()
    max_steps: int = 8
    max_revisions: int = 3
    max_model_calls: int = 3
    max_requests: int = 20
    max_bytes: int = 1_000_000
    max_items: int = 200
    max_amount: int = 0
    total_timeout_seconds: int = 300
    retry_delays: tuple[int, ...] = DEFAULT_RETRY_DELAYS
    allow_network: bool = False
    publish_endpoints: tuple[str, ...] = ()
    web_endpoints: tuple[str, ...] = ()


def load_delegation_config(config: dict, home: Path) -> DelegationConfig:
    spec = config.get("delegation", {})
    allowed_keys = {
        "enabled", "allowed_roots", "max_steps", "max_revisions", "max_model_calls",
        "max_requests", "max_bytes", "max_items", "max_amount", "total_timeout_seconds",
        "retry_delays", "allow_network", "publish_endpoints", "web_endpoints",
    }
    if not isinstance(spec, dict) or spec.keys() - allowed_keys:
        raise ValueError("Unexpected [delegation] configuration key")
    enabled = spec.get("enabled", False)
    if type(enabled) is not bool:
        raise ValueError("delegation.enabled must be a boolean")
    roots = spec.get("allowed_roots", [])
    if not isinstance(roots, list) or any(not isinstance(item, str) or not item.strip()
                                          for item in roots):
        raise ValueError("delegation.allowed_roots must be a list of paths")
    resolved_roots = []
    for item in roots:
        path = Path(item).expanduser()
        if not path.is_absolute():
            path = home / path
        resolved_roots.append(str(path.resolve()))

    def positive(key, default, low=1, high=10_000_000):
        value = spec.get(key, default)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"delegation.{key} must be an integer from {low} to {high}")
        return value

    delays = spec.get("retry_delays", list(DEFAULT_RETRY_DELAYS))
    if (not isinstance(delays, list) or not delays
            or any(type(item) is not int or not 0 <= item <= 86400 for item in delays)):
        raise ValueError("delegation.retry_delays must be a list of nonnegative seconds")
    allow_network = spec.get("allow_network", False)
    if type(allow_network) is not bool:
        raise ValueError("delegation.allow_network must be a boolean")
    endpoints = spec.get("publish_endpoints", [])
    if not isinstance(endpoints, list) or any(
            not isinstance(item, str) or not item.strip() for item in endpoints):
        raise ValueError("delegation.publish_endpoints must be a list of origins")
    resolved_endpoints = []
    for item in endpoints:
        from urllib.parse import urlsplit
        parts = urlsplit(item.strip())
        if parts.scheme not in ("http", "https") or not parts.netloc or parts.path not in ("", "/"):
            raise ValueError("delegation.publish_endpoints entries must be http(s) origins")
        resolved_endpoints.append(f"{parts.scheme}://{parts.netloc}".lower())
    web = spec.get("web_endpoints", [])
    if not isinstance(web, list) or any(
            not isinstance(item, str) or not item.strip() for item in web):
        raise ValueError("delegation.web_endpoints must be a list of origins")
    resolved_web = []
    for item in web:
        from urllib.parse import urlsplit
        parts = urlsplit(item.strip())
        if parts.scheme not in ("http", "https") or not parts.netloc or parts.path not in ("", "/"):
            raise ValueError("delegation.web_endpoints entries must be http(s) origins")
        resolved_web.append(f"{parts.scheme}://{parts.netloc}".lower())
    return DelegationConfig(
        enabled=enabled, allowed_roots=tuple(resolved_roots),
        max_steps=positive("max_steps", 8), max_revisions=positive("max_revisions", 3, 0),
        max_model_calls=positive("max_model_calls", 3, 0),
        max_requests=positive("max_requests", 20), max_bytes=positive("max_bytes", 1_000_000),
        max_items=positive("max_items", 200), max_amount=positive("max_amount", 0, 0),
        total_timeout_seconds=positive("total_timeout_seconds", 300),
        retry_delays=tuple(delays), allow_network=allow_network,
        publish_endpoints=tuple(resolved_endpoints), web_endpoints=tuple(resolved_web))


# ---------------------------------------------------------------------------
# Intent classification and input parsing


_INPUT_LINE = re.compile(r"^\s*(?:输入|input|ref)\s*[:：]?\s*([A-Za-z][A-Za-z0-9_-]{0,31})\s*[=＝]\s*(.+?)\s*$",
                         re.I)
_QUOTE_PAIRS = {"“": "”", '"': '"', "‘": "’", "「": "」", "『": "』", "'": "'"}
_DISCUSSION = re.compile(
    r"^(?:请问)?(?:能做吗|可以吗|能不能(?:做|做到)?|可行吗|是否可行|能否做到|能做|怎么做|如何做|行不行)[？?。！!]*$")
_PLAN_ONLY = re.compile(
    r"(?:^|[，,。；;])\s*(?:仅|只)(?:给|要|出|看)?我?(?:方案|计划)|"
    r"^(?:先看|查看|看看|给我)(?:一下)?(?:方案|计划)|(?:仅方案|只要方案|只出方案|只看计划)")
_NEGATED = re.compile(r"(先不要执行|不要执行|别执行|暂不执行|先不执行|不用执行|先别做|不要动手|只讨论|先讨论|仅讨论)")
_PERIODIC = re.compile(r"(每(?:天|日|周|星期|月|小时|分钟|周[一二三四五六日天])|"
                       r"(?:以后|今后|从下周一开始|从明天开始|之后每).{0,20}(?:每|定时|周期))")
_VIEW_PLAN = re.compile(r"^(?:查看|看看|显示)?方案\s*#?(\d{1,12})$")
_VIEW_RUN = re.compile(r"^(?:查看|看看|显示)?任务\s*#?(\d{1,12})$")
_SAVE_PLAN = re.compile(r"^(?:保存为方案|保存方案)(?:\s+(.+))?$")
_RUN_SAVED = re.compile(r"^(?:执行|运行)方案\s*#(\d{1,12})(.*)$", re.S)
_WINDOW = re.compile(r"(?:窗口|window)\s*[:：]?\s*(\d{9,12})(?:\s*[-~,，]\s*(\d{9,12}))?")


def parse_input_lines(text: str) -> tuple[str, dict]:
    inputs = {}
    kept = []
    for line in text.splitlines():
        match = _INPUT_LINE.match(line)
        if match:
            inputs[match.group(1)] = match.group(2).strip().strip('"').strip("'")
        else:
            kept.append(line)
    return "\n".join(kept).strip(), inputs


def classify_intent(text: str, *, direct: bool, enabled: bool) -> dict | None:
    """Classify a Slack message for delegation. None means ordinary routing."""
    if not enabled or not direct:
        return None
    stripped = text.strip()
    if not stripped:
        return None
    if _SAVE_PLAN.match(stripped):
        return {"intent": "save_plan", "name": _SAVE_PLAN.match(stripped).group(1)}
    if _VIEW_PLAN.match(stripped):
        return {"intent": "view_plan", "saved_plan_id": int(_VIEW_PLAN.match(stripped).group(1))}
    if _VIEW_RUN.match(stripped):
        return {"intent": "view_run", "run_id": int(_VIEW_RUN.match(stripped).group(1))}
    match = _RUN_SAVED.match(stripped)
    if match:
        rest = match.group(2)
        window = _WINDOW.search(rest)
        return {"intent": "execute_saved", "saved_plan_id": int(match.group(1)),
                "window_start": float(window.group(1)) if window else None,
                "window_end": float(window.group(2) or window.group(1)) if window else None}
    # Quoted text never triggers delegation.
    if stripped[0] in _QUOTE_PAIRS and stripped.endswith(_QUOTE_PAIRS[stripped[0]]):
        return {"intent": "quoted"}
    if stripped.startswith(">"):
        return {"intent": "quoted"}
    if re.match(r"^(引用|原话|转述)[:：]", stripped):
        return {"intent": "quoted"}
    if _DISCUSSION.match(stripped):
        return {"intent": "discussion"}
    if _PLAN_ONLY.search(stripped):
        return {"intent": "plan_only"}
    if _NEGATED.search(stripped):
        return {"intent": "negated"}
    if _PERIODIC.search(stripped):
        return {"intent": "periodic"}
    return {"intent": "execute"}


def parse_periodic(text: str, default_tz: str = "UTC") -> dict:
    """Extract timezone and schedule from an explicit periodic delegation."""
    zone = default_tz
    if "北京时间" in text:
        zone = "Asia/Shanghai"
    match = re.search(r"\b([A-Za-z_]+/[A-Za-z0-9_+\-]+)\b", text)
    if match and match.group(1) != "北京时间":
        zone = match.group(1)
    if "UTC" in text:
        zone = "UTC"
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        raise DelegationError("invalid_timezone", "Unknown timezone") from None
    if not any(word in text for word in ("每", "从下周", "从明天", "以后", "之后")):
        raise DelegationError("missing_schedule", "No explicit periodic schedule")
    # Every N minutes/hours.
    every = re.search(r"每\s*(\d{1,3})\s*(分钟|小时)", text)
    if every:
        seconds = int(every.group(1)) * (60 if every.group(2) == "分钟" else 3600)
        try:
            seconds = validate_every(seconds)
        except ValueError:
            raise DelegationError("invalid_schedule", "Interval out of range") from None
        return {"kind": "every", "spec": str(seconds), "timezone": zone,
                "next_after": None}
    hour = None
    minute = 0
    chinese = re.search(r"([一二两三四五六七八九十]{1,3})点(半)?", text)
    digits = re.search(r"(?<!\d)(\d{1,2})(?:[:：](\d{2})|点)(半)?", text)
    period = re.search(r"(上午|早上|早晨|下午|晚上|中午)", text)
    if chinese:
        mapping = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6,
                   "七": 7, "八": 8, "九": 9, "十": 10}
        raw = chinese.group(1)
        if raw == "十":
            hour = 10
        elif raw.startswith("十"):
            hour = 10 + mapping.get(raw[1:], 0)
        elif len(raw) == 1:
            hour = mapping.get(raw, 0)
        else:
            hour = 0
        if chinese.group(2):
            minute = 30
    elif digits:
        hour = int(digits.group(1))
        minute = int(digits.group(2) or 0)
        if digits.group(3):
            minute = 30
    if hour is None or not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise DelegationError("missing_time", "No explicit local time")
    if period and period.group(1) in ("下午", "晚上") and hour < 12:
        hour += 12
    weekday = re.search(r"每周([一二三四五六日天])", text)
    if weekday:
        dow = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 0, "天": 0}[weekday.group(1)]
        spec = f"{minute} {hour} * * {dow}"
        kind = "cron"
    elif re.search(r"每天|每日", text):
        spec = f"{minute} {hour} * * *"
        kind = "cron"
    elif re.search(r"每月", text):
        day = re.search(r"每月\s*(\d{1,2})\s*[日号]", text)
        if not day:
            raise DelegationError("missing_schedule", "Monthly rule needs a day")
        spec = f"{minute} {hour} {int(day.group(1))} * *"
        kind = "cron"
    elif re.search(r"每小时", text):
        spec = f"{minute} * * * *"
        kind = "cron"
    else:
        raise DelegationError("missing_schedule", "No explicit periodic schedule")
    try:
        parse_cron(spec)
    except CronError:
        raise DelegationError("invalid_schedule", "Invalid cron expression") from None
    next_after = "next_week" if "从下周" in text else None
    return {"kind": kind, "spec": spec, "timezone": zone, "next_after": next_after}


# ---------------------------------------------------------------------------
# Timezone-aware rule scheduling


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise DelegationError("invalid_timezone", "Unknown timezone") from None


def next_due_tz(kind: str, spec: str, tz_name: str, after: float, *,
                next_after: str | None = None) -> float:
    zone = _zone(tz_name)
    if kind == "every":
        try:
            interval = validate_every(int(spec))
        except ValueError:
            raise DelegationError("invalid_schedule", "Interval out of range") from None
        return after + interval
    if kind != "cron":
        raise DelegationError("invalid_schedule", "Unknown schedule kind")
    try:
        cron = parse_cron(spec)
    except CronError:
        raise DelegationError("invalid_schedule", "Invalid cron expression") from None
    local_after = datetime.fromtimestamp(after, timezone.utc).astimezone(zone)
    if next_after == "next_week":
        days_ahead = 7 - local_after.weekday()
        if days_ahead <= 0:
            days_ahead += 7
        start = (local_after + timedelta(days=days_ahead)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        search_from = start.timestamp() - 60
    else:
        search_from = after
    start_dt = datetime.fromtimestamp(search_from, timezone.utc).astimezone(zone)
    day = start_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    for offset in range(0, 366 * 5):
        current = day + timedelta(days=offset)
        if not _day_matches(cron, current):
            continue
        for hour in cron.hours:
            for minute in cron.minutes:
                local = current.replace(hour=hour, minute=minute)
                stamp = local.timestamp()
                if stamp <= search_from:
                    continue
                # Nonexistent local times during DST jumps are skipped.
                actual = datetime.fromtimestamp(stamp, timezone.utc).astimezone(zone)
                if (actual.hour, actual.minute) != (hour, minute):
                    continue
                if next_after == "next_week" and stamp < start.timestamp():
                    continue
                if stamp <= after:
                    continue
                return stamp
    raise DelegationError("invalid_schedule", "Cron expression has no occurrence")


def _day_matches(cron, day: datetime) -> bool:
    if day.month not in cron.months:
        return False
    dom_ok = day.day in cron.days
    dow_ok = (day.weekday() + 1) % 7 in cron.weekdays
    if not cron.dom_star and not cron.dow_star:
        return dom_ok or dow_ok
    return dom_ok and dow_ok


# ---------------------------------------------------------------------------
# Plan validation


def validate_plan(plan, config: DelegationConfig, inputs: dict, *,
                  data_class: str = "personal", home: Path | None = None,
                  previous_plan: dict | None = None) -> dict:
    if not isinstance(plan, dict):
        raise DelegationError("invalid_plan", "Plan must be a JSON object")
    unknown = set(plan) - {"revision", "steps", "checks"}
    if unknown:
        raise DelegationError("invalid_plan", "Plan contains unsupported fields")
    revision = plan.get("revision")
    if type(revision) is not int or revision < 1:
        raise DelegationError("invalid_plan", "Plan revision must be a positive integer")
    if previous_plan is not None and revision <= previous_plan.get("revision", 0):
        raise DelegationError("invalid_plan", "New revision must be higher than the previous one")
    steps = plan.get("steps")
    if not isinstance(steps, list) or not steps:
        raise DelegationError("invalid_plan", "Plan needs at least one step")
    if len(steps) > config.max_steps:
        raise DelegationError("plan_too_large", "Plan exceeds maximum steps")
    checks = plan.get("checks", [])
    if not isinstance(checks, list) or any(
            not isinstance(item, str) or item not in capabilities.CHECK_NAMES for item in checks):
        raise DelegationError("invalid_plan", "Unknown completion check")
    if len(checks) != len(set(checks)):
        raise DelegationError("invalid_plan", "Duplicate completion check")
    ids = []
    for step in steps:
        if not isinstance(step, dict):
            raise DelegationError("invalid_plan", "Step must be an object")
        try:
            _, cap = capabilities.validate_step_shape(step)
        except capabilities.CapabilityError as exc:
            raise DelegationError(exc.code, str(exc)) from None
        if data_class not in cap.data_classes:
            raise DelegationError("data_class_not_allowed", "Capability does not allow this data class")
        step_id = step["id"]
        if step_id in ids:
            raise DelegationError("invalid_plan", "Duplicate step id")
        ids.append(step_id)
        for key, value in step.items():
            if key in ("id", "cap"):
                continue
            refs = value if isinstance(value, list) else [value]
            for item in refs:
                if isinstance(item, str) and item.startswith("ref:"):
                    if item[4:] not in inputs:
                        raise DelegationError("missing_input", "Plan references unknown input")
                if isinstance(item, str) and item.startswith("step:"):
                    if item[5:] == step_id:
                        raise DelegationError("invalid_plan", "Step depends on itself")
            if step["cap"].startswith("file.read") and "path" in step:
                raw = step["path"]
                if isinstance(raw, str) and not raw.startswith("ref:"):
                    _validate_static_path(raw, config)
    # Dependency existence and acyclic check.
    graph = {step_id: set() for step_id in ids}
    for step in steps:
        for key, value in step.items():
            if key in ("id", "cap"):
                continue
            refs = value if isinstance(value, list) else [value]
            for item in refs:
                if isinstance(item, str) and item.startswith("step:"):
                    dep = item[5:]
                    if dep not in graph:
                        raise DelegationError("invalid_plan", "Step references unknown step")
                    graph[step["id"]].add(dep)
    visiting, visited = set(), set()

    def visit(node):
        if node in visited:
            return
        if node in visiting:
            raise DelegationError("invalid_plan", "Plan has a dependency cycle")
        visiting.add(node)
        for dep in graph[node]:
            visit(dep)
        visiting.discard(node)
        visited.add(node)

    for node in graph:
        visit(node)
    # Reject adjustments that alter already completed steps.
    if previous_plan is not None:
        prev_steps = {step["id"]: step for step in previous_plan.get("steps", [])}
        completed = previous_plan.get("_completed", {})
        new_steps = {step["id"]: step for step in steps}
        for step_id, snapshot in completed.items():
            if step_id not in new_steps or new_steps[step_id] != snapshot:
                raise DelegationError("invalid_adjustment", "Completed step cannot change")
        if all(new_steps.get(step["id"]) == prev_steps.get(step["id"]) for step in steps) and len(steps) == len(prev_steps):
            raise DelegationError("no_progress", "Adjusted plan is identical to the previous plan")
    return {"revision": revision, "steps": steps, "checks": checks}


def _validate_static_path(raw: str, config: DelegationConfig) -> None:
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw or "\n" in raw:
        raise DelegationError("invalid_path", "Invalid path in plan")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        if not config.allowed_roots:
            raise DelegationError("path_not_allowed", "No approved root configured")
        path = Path(config.allowed_roots[0]) / path
    resolved = path.resolve()
    if not any(resolved == Path(root) or Path(root) in resolved.parents
               for root in config.allowed_roots):
        raise DelegationError("path_not_allowed", "Path is outside approved roots")
    if ".." in Path(raw).parts or path.is_symlink():
        raise DelegationError("path_not_allowed", "Unsafe path in plan")


def topo_order(steps: list[dict]) -> list[dict]:
    by_id = {step["id"]: step for step in steps}
    deps = {}
    for step in steps:
        refs = set()
        for key, value in step.items():
            if key in ("id", "cap"):
                continue
            items = value if isinstance(value, list) else [value]
            for item in items:
                if isinstance(item, str) and item.startswith("step:"):
                    refs.add(item[5:])
        deps[step["id"]] = refs
    ordered, done = [], set()
    remaining = list(steps)
    while remaining:
        progressed = False
        for step in list(remaining):
            if deps[step["id"]] <= done:
                ordered.append(step)
                done.add(step["id"])
                remaining.remove(step)
                progressed = True
        if not progressed:
            raise DelegationError("invalid_plan", "Plan has a dependency cycle")
    return ordered


# ---------------------------------------------------------------------------
# Planner invocation


def _planner_prompt(goal_text: str, inputs: dict, config: DelegationConfig, *,
                    data_class: str, previous: dict | None = None, facts: dict | None = None) -> str:
    public = data_class == "public"
    spec = {
        "goal": goal_text,
        "input_names": sorted(inputs.keys()),
        "capabilities": capabilities.catalog_description(),
        "allowed_step_keys": sorted(capabilities.STEP_KEYS),
        "allowed_checks": sorted(capabilities.CHECK_NAMES),
        "limits": {"max_steps": config.max_steps},
    }
    if previous is not None:
        spec["previous_plan"] = previous
    if facts is not None:
        spec["facts"] = facts
    return (
        "You are a planning component. Return ONLY a JSON object with keys "
        "revision, steps and checks. Each step has id, cap and capability inputs. "
        "Use only listed capabilities and input references like ref:name or step:id. "
        "Never include commands, credentials, recipients, permissions or extra fields. "
        "The JSON object must be directly executable by a trusted validator.\n\n"
        + json.dumps(spec, ensure_ascii=False, sort_keys=True))


def _select_planner_candidates(config: dict, data_class: str, tried: set[str],
                               state, now: float):
    catalog = load_models_config(config)
    if catalog.legacy:
        return []
    result = []
    for candidate in catalog.auto_candidates(data_class):
        if candidate.alias in tried:
            continue
        if candidate.pricing != "free":
            continue
        result.append(candidate)
    return result


def _charge(state, run_id: int, charges: dict, now: float) -> None:
    with state.write_transaction():
        row = state.db.execute("SELECT limits,used FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise DelegationError("unknown_run", "Run not found")
        limits = json.loads(row["limits"])
        used = json.loads(row["used"])
        for key, value in charges.items():
            limit = limits.get("max_" + key)
            if limit is not None and used.get(key, 0) + value > limit:
                raise DelegationError("budget_exhausted", f"Budget exceeded: {key}")
            used[key] = used.get(key, 0) + value
        state.db.execute("UPDATE runs SET used=?,updated=? WHERE id=?",
                         (json.dumps(used), now, run_id))


def call_planner(state, config: dict, home: Path, *, run_id: int, goal_text: str,
                 inputs: dict, delegation_config: DelegationConfig, data_class: str,
                 revision: int, previous: dict | None = None, facts: dict | None = None,
                 model_hook=None, now: float | None = None, candidate=None,
                 approval_id=None) -> tuple[dict, str]:
    """Ask the planner (or an injected hook) for one JSON plan."""
    now = time.time() if now is None else now
    prompt = _planner_prompt(goal_text, inputs, delegation_config, data_class=data_class,
                             previous=previous, facts=facts)
    if model_hook is not None:
        result = model_hook(prompt, {"goal": goal_text, "inputs": sorted(inputs),
                                     "revision": revision})
        if isinstance(result, dict):
            return result, "hook"
        if isinstance(result, str):
            try:
                return json.loads(result), "hook"
            except ValueError:
                raise DelegationError("invalid_plan", "Planner did not return JSON") from None
        raise DelegationError("invalid_plan", "Planner returned no plan")
    tried: set[str] = set()
    if candidate is not None:
        candidates = [candidate]
    else:
        candidates = _select_planner_candidates(config, data_class, tried, state, now)
    if not candidates:
        raise DelegationError("no_model_route", "No qualified free model route is available")
    digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
    last_error = None
    for current in candidates:
        amount = None
        if getattr(current, "pricing", "unknown") == "paid":
            amount = current.unit_price
            try:
                _charge(state, run_id, {"amount": amount}, now)
            except DelegationError as exc:
                raise exc
        try:
            result = transport.call_model(
                state, config, current, prompt, timeout=60, data_class=data_class,
                run_id=run_id, step_id="plan", plan_revision=revision,
                input_digest=digest, idempotency_key=f"plan:{run_id}:{revision}:{current.alias}",
                approval_id=approval_id, amount=amount, now=now)
        except transport.TransportError as exc:
            last_error = exc
            if exc.code in ("rate_limit", "quota", "pool_exhausted", "pool_amount_exhausted",
                            "cooling_down", "cooling_manual"):
                tried.add(current.alias)
                continue
            raise DelegationError(exc.code, "Planner request failed") from None
        text = result["text"].strip()
        try:
            plan = json.loads(text)
        except ValueError:
            raise DelegationError("invalid_plan", "Planner did not return valid JSON") from None
        return plan, result["request_id"]
    raise DelegationError(last_error.code if last_error else "all_unavailable",
                          "No planner route succeeded")


# ---------------------------------------------------------------------------
# Run creation and storage


def _binding_key(binding) -> str:
    if isinstance(binding, (list, tuple)):
        return ":".join(str(item) for item in binding)
    return str(binding)


def _business_key(owner: str, binding, goal_text: str, *, saved_plan_id, rule_id,
                  window_start, window_end, inputs: dict, request_id: str | None) -> str:
    if window_start is not None and window_end is not None:
        # Windowed runs share one business key across CLI, Slack and scheduled
        # triggers for the same owner, saved plan/target, window and parameters.
        raw = json.dumps({
            "owner": owner,
            "plan": saved_plan_id or rule_id or goal_text,
            "window": [float(window_start), float(window_end)],
            "inputs": {k: str(v) for k, v in sorted(inputs.items())},
        }, sort_keys=True, ensure_ascii=False)
        return "w:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    raw = f"m:{owner}:{_binding_key(binding)}:{request_id or uuid.uuid4().hex}"
    return raw


def _limits_dict(config: DelegationConfig, overrides: dict | None) -> dict:
    limits = {
        "max_steps": config.max_steps, "max_revisions": config.max_revisions,
        "max_model_calls": config.max_model_calls, "max_requests": config.max_requests,
        "max_bytes": config.max_bytes, "max_items": config.max_items,
        "max_amount": config.max_amount,
        "total_timeout_seconds": config.total_timeout_seconds,
    }
    if overrides:
        for key, value in overrides.items():
            if value is not None:
                limits[key] = value
    return limits


def _empty_used() -> dict:
    return {"steps": 0, "revisions": 0, "model_calls": 0, "requests": 0,
            "bytes": 0, "items": 0, "amount": 0}


def submit_goal(state, config: dict, home: Path, *, owner: str, binding,
                channel: str | None, thread_ts: str | None, request_text: str,
                goal_text: str, intent: str, inputs: dict | None = None,
                data_class: str = "personal", event_id: str | None = None,
                request_id: str | None = None, window_start: float | None = None,
                window_end: float | None = None, saved_plan_id: int | None = None,
                explicit_plan: dict | None = None, plan_only: bool = False,
                limits_overrides: dict | None = None, rule_id: int | None = None,
                periodic: dict | None = None, now: float | None = None,
                model_hook=None, create_task: bool = True) -> dict:
    """Persist one goal/run (and task when executable) with request dedupe."""
    now = time.time() if now is None else now
    dcfg = load_delegation_config(config, home)
    inputs = {k: str(v) for k, v in (inputs or {}).items()}
    binding_text = _binding_key(binding)
    with state.write_transaction():
        if event_id is not None:
            existing = state.db.execute(
                "SELECT * FROM triggers WHERE event_id=? AND binding=?",
                (event_id, binding_text)).fetchone()
            if existing is not None and existing["run_id"]:
                return {"run_id": existing["run_id"], "goal_id": existing["goal_id"],
                        "task_id": None, "reused": True}
        key = _business_key(owner, binding, goal_text, saved_plan_id=saved_plan_id,
                            rule_id=rule_id, window_start=window_start,
                            window_end=window_end, inputs=inputs, request_id=request_id)
        existing = state.db.execute("SELECT * FROM runs WHERE business_key=?", (key,)).fetchone()
        if existing is not None:
            if event_id is not None:
                state.db.execute("""INSERT OR IGNORE INTO triggers
                    (request_id,event_id,goal_id,run_id,binding,owner,channel,thread_ts,kind,created)
                    VALUES (?,?,?,?,?,?,?,?,?,?)""", (
                    request_id, event_id, existing["goal_id"], existing["id"], binding_text,
                    owner, channel, thread_ts, "manual", now))
            return {"run_id": existing["id"], "goal_id": existing["goal_id"],
                    "task_id": existing["task_id"], "reused": True}
        goal_status = "needs_input" if intent == "needs_input" else "planning"
        cur = state.db.execute("""INSERT INTO goals
            (owner,binding,channel,thread_ts,event_id,request_text,goal_text,intent,status,
             inputs,constraints,saved_plan_id,rule_id,created,updated)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
            owner, binding_text, channel, thread_ts, event_id, request_text, goal_text,
            intent, goal_status, json.dumps(inputs, ensure_ascii=False),
            json.dumps({"data_class": data_class}, ensure_ascii=False),
            saved_plan_id, rule_id, now, now))
        goal_id = cur.lastrowid
        limits = _limits_dict(dcfg, limits_overrides)
        cur = state.db.execute("""INSERT INTO runs
            (goal_id,saved_plan_id,rule_id,owner,binding,business_key,goal_text,status,
             window_start,window_end,trigger_kind,trigger_ref,limits,used,created,updated)
            VALUES (?,?,?,?,?,?,?,'planning',?,?,?,?,?,?,?,?)""", (
            goal_id, saved_plan_id, rule_id, owner, binding_text, key, goal_text,
            window_start, window_end, "periodic" if intent == "periodic" else "manual",
            event_id or request_id, json.dumps(limits), json.dumps(_empty_used()), now, now))
        run_id = cur.lastrowid
        state.db.execute("""INSERT INTO triggers
            (request_id,event_id,goal_id,run_id,binding,owner,channel,thread_ts,kind,created)
            VALUES (?,?,?,?,?,?,?,?,?,?)""", (
            request_id, event_id, goal_id, run_id, binding_text, owner, channel,
            thread_ts, intent, now))
        if intent == "needs_input":
            # Keep the goal and run id; ask only for the missing key input.
            state.db.execute("UPDATE runs SET status='needs_input',updated=? WHERE id=?",
                             (now, run_id))
            task_id = None
            if create_task:
                task_id = state.enqueue(goal_text, now)
                state.db.execute("""UPDATE tasks SET status='needs_input', finished=?,
                    result=?, run_id=? WHERE id=?""", (
                    now, "缺少必要输入。请在同一私信补充：输入 名称=路径（可多行）。",
                    run_id, task_id))
                state.db.execute("UPDATE runs SET task_id=? WHERE id=?", (task_id, run_id))
                state.db.execute("""UPDATE goals SET status='needs_input' WHERE id=?""", (goal_id,))
            return {"run_id": run_id, "goal_id": goal_id, "task_id": task_id,
                    "status": "needs_input", "reused": False}
        task_id = None
        if create_task:
            task_id = state.enqueue(goal_text, now)
            state.db.execute("UPDATE tasks SET run_id=?, data_class=? WHERE id=?",
                             (run_id, data_class, task_id))
            state.db.execute("UPDATE runs SET task_id=? WHERE id=?", (task_id, run_id))
        result = {"run_id": run_id, "goal_id": goal_id, "task_id": task_id,
                  "status": "planning", "reused": False}
        # Explicit/saved plans can be validated immediately at ingress.
        plan = explicit_plan
        if plan is None and saved_plan_id is not None:
            saved = state.db.execute("SELECT * FROM saved_plans WHERE id=? AND owner=?",
                                     (saved_plan_id, owner)).fetchone()
            if saved is None:
                state.db.execute("UPDATE runs SET status='failed',error_code='unknown_plan',updated=? WHERE id=?",
                                 (now, run_id))
                state.db.execute("UPDATE goals SET status='failed',updated=? WHERE id=?",
                                 (now, goal_id))
                if task_id is not None:
                    state.db.execute("""UPDATE tasks SET status='failed',finished=?,error=?,
                        error_code='unknown_plan' WHERE id=?""", (
                        now, "Saved plan not found.", task_id))
                return {**result, "status": "failed", "error_code": "unknown_plan"}
            plan = json.loads(saved["plan"])
            if plan.get("revision") != 1:
                plan = {**plan, "revision": 1}
        if plan is not None:
            try:
                normalized = validate_plan(plan, dcfg, inputs, data_class=data_class, home=home)
            except DelegationError as exc:
                state.db.execute("""UPDATE runs SET status='failed',error_code=?,updated=?
                    WHERE id=?""", (exc.code, now, run_id))
                state.db.execute("UPDATE goals SET status='failed',updated=? WHERE id=?",
                                 (now, goal_id))
                if task_id is not None:
                    state.db.execute("""UPDATE tasks SET status='failed',finished=?,error=?,
                        error_code=? WHERE id=?""", (
                        now, "Plan validation failed.", exc.code, task_id))
                return {**result, "status": "failed", "error_code": exc.code}
            _store_plan(state, goal_id, run_id, normalized, now)
            state.db.execute("""UPDATE runs SET plan_revision=?,status='queued',updated=?
                WHERE id=?""", (normalized["revision"], now, run_id))
            state.db.execute("UPDATE goals SET status='planned',updated=? WHERE id=?",
                             (now, goal_id))
            result["status"] = "queued"
    return result


def _store_plan(state, goal_id: int, run_id: int, plan: dict, now: float) -> None:
    state.db.execute("""INSERT INTO plans(goal_id,revision,plan,status,created)
        VALUES (?,?,?,'active',?)""", (goal_id, plan["revision"], json.dumps(plan, ensure_ascii=False), now))
    for step in topo_order(plan["steps"]):
        deps = []
        args = {}
        for key, value in step.items():
            if key in ("id", "cap"):
                continue
            args[key] = value
            items = value if isinstance(value, list) else [value]
            for item in items:
                if isinstance(item, str) and item.startswith("step:"):
                    deps.append(item[5:])
        state.db.execute("""INSERT OR IGNORE INTO run_steps
            (run_id,step_id,cap,input,depends,status) VALUES (?,?,?,?,?,'pending')""",
                         (run_id, step["id"], step["cap"], json.dumps(args, ensure_ascii=False),
                          json.dumps(deps)))


# ---------------------------------------------------------------------------
# Worker execution


class BudgetExceeded(RuntimeError):
    pass


class ApprovalPending(Exception):
    """A paid route needs one-time approval; the task is paused in the queue."""


def _choose_route(state, config: dict, run: dict, task_id: int, data_class: str, *,
                  step_id: str, plan_revision, input_digest: str, now: float,
                  model_hook=None):
    """Pick a qualified free candidate, or request/bind one paid approval."""
    if model_hook is not None:
        return None, None
    try:
        catalog = load_models_config(config)
    except (ModelConfigError, ValueError):
        raise DelegationError("model_config", "Model configuration is invalid") from None
    if catalog.legacy:
        raise DelegationError("no_model_route", "No qualified free model route is available")
    for candidate in catalog.auto_candidates(data_class):
        if candidate.pricing == "free":
            return candidate, None
    limits = json.loads(run["limits"])
    used = json.loads(run["used"])
    remaining = max(0, limits.get("max_amount", 0) - used.get("amount", 0))
    paid = [c for c in catalog.paid_candidates(data_class) if c.pricing == "paid"
            and c.unit_price <= remaining]
    if not paid:
        raise DelegationError("no_model_route", "No qualified free model route is available")
    candidate = paid[0]
    approval = state.approval_for_task(task_id, statuses=("pending", "approved"))
    if approval is not None:
        if approval["status"] == "pending":
            if now >= approval["expires_at"]:
                with state.write_transaction():
                    state.db.execute("UPDATE approvals SET status='expired',decided_at=? WHERE id=?",
                                     (now, approval["id"]))
                raise DelegationError("approval_expired", "Paid approval expired")
            raise ApprovalPending()
        columns = approval.keys()
        valid = (
            approval["candidate_alias"] == candidate.alias
            and approval["candidate_fingerprint"] == candidate.fingerprint()
            and (("run_id" not in columns) or approval["run_id"] in (None, run["id"]))
            and (("step_id" not in columns) or approval["step_id"] in (None, step_id))
            and (("plan_revision" not in columns)
                 or approval["plan_revision"] in (None, plan_revision))
            and (("input_digest" not in columns)
                 or approval["input_digest"] in (None, input_digest))
            and (("amount_cap" not in columns)
                 or approval["amount_cap"] is None or candidate.unit_price <= approval["amount_cap"])
            and (("currency" not in columns)
                 or approval["currency"] in (None, candidate.currency))
        )
        if not valid:
            raise DelegationError("approval_mismatch", "Approval no longer matches this step")
        return candidate, approval["id"]
    state.pause_for_approval(
        task_id, candidate=candidate, reason="paid_route",
        context_scope="委派步骤与必要输入", now=now, run_id=run["id"], step_id=step_id,
        plan_revision=plan_revision, input_digest=input_digest,
        amount_cap=min(candidate.unit_price, remaining), currency=candidate.currency)
    raise ApprovalPending()


def _load_run(state, run_id: int):
    row = state.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if row is None:
        raise DelegationError("unknown_run", "Run not found")
    return dict(row)


def _plan_for_run(state, run: dict) -> tuple[dict, int]:
    row = state.db.execute("""SELECT * FROM plans WHERE goal_id=? AND status='active'
        ORDER BY revision DESC LIMIT 1""", (run["goal_id"],)).fetchone()
    if row is None:
        raise DelegationError("missing_plan", "No active plan for this run")
    return json.loads(row["plan"]), row["revision"]


def _step_rows(state, run_id: int) -> dict[str, dict]:
    rows = state.db.execute("SELECT * FROM run_steps WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
    return {row["step_id"]: dict(row) for row in rows}


def _goal_inputs(state, goal_id: int) -> dict:
    row = state.db.execute("SELECT inputs FROM goals WHERE id=?", (goal_id,)).fetchone()
    try:
        return json.loads(row["inputs"]) if row and row["inputs"] else {}
    except ValueError:
        return {}


def _check_deadline(state, run: dict, now: float) -> float | None:
    deadline = run.get("deadline")
    limits = json.loads(run["limits"])
    if deadline is None:
        deadline = now + limits.get("total_timeout_seconds", 300)
        with state.write_transaction():
            state.db.execute("UPDATE runs SET deadline=?,updated=? WHERE id=? AND deadline IS NULL",
                             (deadline, now, run["id"]))
        run["deadline"] = deadline
    return deadline


def _periodic_health(result: dict) -> tuple[bool, str | None]:
    if result.get("coverage") != "complete":
        return False, result.get("error_code") or "incomplete"
    final = result.get("final")
    if capabilities._http_observation(final):
        code = final["status"]
        if not 200 <= code < 300:
            return False, f"http_{code}"
    return True, None


def _record_periodic_health(state, run, result):
    """Classify incident/recovery independently of the last complete data baseline."""
    if run.get("rule_id") is None or run.get("window_end") is None:
        return
    healthy, reason = _periodic_health(result)
    row = state.db.execute(
        """SELECT window_end, result FROM runs WHERE rule_id=? AND id<>?
           AND window_end IS NOT NULL AND result IS NOT NULL
           AND status IN ('succeeded','partial','failed')
           ORDER BY window_end DESC, id DESC LIMIT 1""", (run["rule_id"], run["id"])).fetchone()
    previous = None
    late = bool(row is not None and row["window_end"] >= run["window_end"])
    if row is not None and not late:
        try:
            previous, _ = _periodic_health(json.loads(row["result"]))
        except (ValueError, TypeError, AttributeError):
            pass
    transition = ("late" if late else
                  "recovery" if healthy and previous is False else
                  "anomaly" if not healthy and previous is not False else
                  "unchanged")
    result["health"] = {"healthy": healthy, "reason": reason, "transition": transition}


def _finish_run(state, run: dict, task_id: int, *, status: str, result: dict,
                error_code: str | None = None, now: float | None = None) -> None:
    now = time.time() if now is None else now
    with state.write_transaction():
        if status in ("succeeded", "partial", "failed"):
            _record_periodic_health(state, run, result)
        state.db.execute("""UPDATE runs SET status=?,result=?,error_code=?,updated=?
            WHERE id=?""", (status, json.dumps(result, ensure_ascii=False), error_code, now,
                            run["id"]))
        goal_status = ("succeeded" if status == "succeeded" else
                       "cancelled" if status == "cancelled" else "failed")
        state.db.execute("UPDATE goals SET status=?,updated=? WHERE id=?",
                         (goal_status, now, run["goal_id"]))
    text = _render_result(result)
    has_evidence = bool(result.get("evidence")) and result.get("coverage") in ("complete", "partial")
    if status == "succeeded" or (status == "partial" and has_evidence):
        state.finish(task_id, "succeeded", result=text)
    else:
        state.finish(task_id, "failed", result=text, error=error_code or "Delegation failed.",
                     error_code=error_code or "delegation_failed")


def _render_result(result: dict) -> str:
    output = result.get("final") or {}
    if isinstance(output, dict) and isinstance(output.get("content"), str):
        body = output["content"].strip()
    elif isinstance(output, dict) and isinstance(output.get("conflicts"), list):
        lines = ["冲突清单："]
        for index, item in enumerate(output["conflicts"], 1):
            left, right = item.get("left") or {}, item.get("right") or {}
            lines.append(
                f"{index}. {item.get('start_local')} – {item.get('end_local')} "
                f"{item.get('zone')}（UTC {item.get('start_utc')} – {item.get('end_utc')}）；"
                f"{left.get('label')}（来源 {left.get('source')}） 与 "
                f"{right.get('label')}（来源 {right.get('source')}）")
        body = "\n".join(lines)
    elif isinstance(output, dict) and isinstance(output.get("items"), list):
        lines = []
        for index, item in enumerate(output["items"], 1):
            if isinstance(item, dict):
                lines.append(f"{index}. " + json.dumps(item, ensure_ascii=False))
        body = "\n".join(lines) or "（空）"
    elif result.get("diff") is not None:
        body = json.dumps(result["diff"], ensure_ascii=False, indent=2)
    elif result.get("plan_only") is not None:
        body = result["plan_only"]
    else:
        body = json.dumps(result, ensure_ascii=False, indent=2)
    if result.get("coverage") == "partial":
        gaps = result.get("gaps") or []
        note = "部分成果（未完成步骤：" + "、".join(gaps or ["未知"]) + "）"
        body = note + "\n" + body
    if result.get("diff") is not None and result.get("notify_changes_only"):
        diff = result["diff"]
        if diff.get("late"):
            body = "迟到窗口已归档，不更新比较基线，也不触发恢复通知。"
        elif not diff.get("changed_any"):
            body = "无变化。"
        else:
            lines = []
            for item in diff.get("added", []):
                lines.append("新增：" + json.dumps(item, ensure_ascii=False))
            for item in diff.get("removed", []):
                lines.append("移除：" + json.dumps(item, ensure_ascii=False))
            for item in diff.get("changed", []):
                lines.append("变化：" + json.dumps(item, ensure_ascii=False))
            body = "\n".join(lines)
            if result.get("coverage") == "partial":
                body = "部分取得（有缺口）：\n" + body
    health = result.get("health") or {}
    if health.get("transition") == "anomaly":
        body = f"异常：{health.get('reason')}\n" + body
    elif health.get("transition") == "recovery":
        body = "已恢复。\n" + body
    return body


def _result_contract(run: dict, *, status: str, steps: list[dict], evidence: list[dict],
                     final, coverage: str, error_code: str | None, gaps: list[str],
                     diff=None, adjustments: list[dict] | None = None,
                     plan_only: str | None = None) -> dict:
    attempt_refs = []
    return {
        "schema": "vardnox.run.v1", "run_id": run["id"], "goal": run["goal_text"],
        "plan_revision": run.get("plan_revision"), "status": status,
        "window": {"start": run.get("window_start"), "end": run.get("window_end")},
        "adjustments": adjustments or [], "steps": steps, "coverage": coverage,
        "items": (final.get("conflicts") or final.get("items")) if isinstance(final, dict) else None,
        "final": final, "diff": diff, "evidence": evidence, "gaps": gaps,
        "error_code": error_code, "next_action": "none" if coverage == "complete" else "review",
        "attempt_refs": attempt_refs, "plan_only": plan_only,
        "delivery": {"task_id": run.get("task_id")},
    }


def _make_model_call(state, config: dict, home: Path, run: dict, step_id: str,
                     dcfg: DelegationConfig, data_class: str, timeout: float, *,
                     model_hook=None, now: float | None = None):
    def call(prompt: str, payload):
        now2 = time.time() if now is None else now
        text = prompt
        if payload is not None:
            text = prompt + "\n\nInput:\n" + json.dumps(payload, ensure_ascii=False)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        if model_hook is not None:
            _charge(state, run["id"], {"model_calls": 1, "requests": 1}, now2)
            result = model_hook(prompt, payload)
            if not isinstance(result, dict) or not str(result.get("text", "")).strip():
                raise capabilities.CapabilityError("model_failed", "Model returned no text")
            return {"text": str(result["text"]), "model": result.get("model", "hook"),
                    "candidate": result.get("candidate", "hook"), "request_id": "hook"}
        candidate, approval_id = _choose_route(
            state, config, run, run["task_id"], data_class, step_id=step_id,
            plan_revision=run.get("plan_revision"), input_digest=digest, now=now2,
            model_hook=None)
        _charge(state, run["id"], {"model_calls": 1, "requests": 1}, now2)
        amount = None
        if getattr(candidate, "pricing", "unknown") == "paid":
            amount = candidate.unit_price
            _charge(state, run["id"], {"amount": amount}, now2)
            try:
                result = transport.call_model(
                    state, config, candidate, text, timeout=max(1, min(120, timeout)),
                    data_class=data_class, run_id=run["id"], step_id=step_id,
                    plan_revision=run.get("plan_revision"), input_digest=digest,
                    idempotency_key=f"step:{run['id']}:{step_id}:{candidate.alias}",
                    approval_id=approval_id, amount=amount, now=now2)
            except transport.TransportError as exc:
                raise capabilities.CapabilityError(exc.code, "Model step failed") from None
        else:
            tried = set()
            result = None
            last = None
            for current in _select_planner_candidates(config, data_class, tried, state, now2):
                try:
                    result = transport.call_model(
                        state, config, current, text, timeout=max(1, min(120, timeout)),
                        data_class=data_class, run_id=run["id"], step_id=step_id,
                        plan_revision=run.get("plan_revision"), input_digest=digest,
                        idempotency_key=f"step:{run['id']}:{step_id}:{current.alias}",
                        now=now2)
                    break
                except transport.TransportError as exc:
                    last = exc
                    if exc.code in ("rate_limit", "quota", "pool_exhausted",
                                    "pool_amount_exhausted", "cooling_down", "cooling_manual"):
                        tried.add(current.alias)
                        continue
                    raise capabilities.CapabilityError(exc.code, "Model step failed") from None
            if result is None:
                raise capabilities.CapabilityError(last.code if last else "no_model_route",
                                                   "No model route succeeded")
        return {"text": result["text"], "model": result["model"],
                "candidate": result["candidate"], "request_id": result["request_id"]}
    return call


def _collect_evidence(step_id: str, output: dict) -> list[dict]:
    items = []
    if isinstance(output, dict):
        for key in ("source_ref", "sha256", "observed_at"):
            pass
        if output.get("source_ref") or output.get("sha256"):
            items.append({
                "step_id": step_id, "source_ref": output.get("source_ref"),
                "observed_at": output.get("observed_at"),
                "sha256": output.get("sha256"),
            })
        if isinstance(output.get("items"), list):
            for item in output["items"]:
                if isinstance(item, dict) and (item.get("source") or item.get("url")):
                    items.append({
                        "step_id": step_id, "source_ref": item.get("source") or item.get("url"),
                        "observed_at": output.get("observed_at"),
                        "sha256": output.get("sha256"),
                    })
    return items


def _count_items(output) -> int:
    if not isinstance(output, dict):
        return 0
    if isinstance(output.get("count"), int):
        return output["count"]
    if isinstance(output.get("conflict_count"), int):
        return output["conflict_count"]
    for key in ("items", "conflicts"):
        if isinstance(output.get(key), list):
            return len(output[key])
    return 0


def _error_code(exc: Exception) -> tuple[str, bool]:
    if isinstance(exc, capabilities.CapabilityError):
        return exc.code, exc.retryable
    if isinstance(exc, DelegationError):
        return exc.code, False
    return "unknown", False


def _browser_config(config: dict):
    """Return the browser configuration for delegation browser steps, or None."""
    try:
        from .browser import load_browser_config
        return load_browser_config(config)
    except (ValueError, TypeError):
        return None


def _apply_adjustment(state, config, home, run: dict, dcfg: DelegationConfig,
                      plan: dict, steps: dict, failed_step: dict, error_code: str,
                      evidence: list[dict], data_class: str, model_hook, now: float) -> dict | None:
    limits = json.loads(run["limits"])
    used = json.loads(run["used"])
    if used.get("revisions", 0) >= limits.get("max_revisions", 0):
        return None
    if model_hook is None:
        if not _select_planner_candidates(config, data_class, set(), state, now):
            return None
    try:
        _charge(state, run["id"], {"revisions": 1, "model_calls": 1, "requests": 1}, now)
    except DelegationError:
        return None
    plan_steps = {step["id"]: step for step in plan.get("steps", [])}
    completed = {}
    for step_id, row in steps.items():
        if row["status"] == "succeeded" and step_id in plan_steps:
            completed[step_id] = json.loads(json.dumps(plan_steps[step_id]))
    previous = json.loads(json.dumps(plan))
    previous["_completed"] = completed
    facts = {
        "failed_step": failed_step.get("step_id"),
        "error_code": error_code,
        "completed_steps": [sid for sid, row in steps.items() if row["status"] == "succeeded"],
        "pending_steps": [sid for sid, row in steps.items() if row["status"] == "pending"],
        "evidence": evidence[-10:],
    }
    try:
        new_plan, _ = call_planner(
            state, config, home, run_id=run["id"], goal_text=run["goal_text"],
            inputs=_goal_inputs(state, run["goal_id"]), delegation_config=dcfg,
            data_class=data_class, revision=plan["revision"] + 1, previous=previous,
            facts=facts, model_hook=model_hook, now=now)
        normalized = validate_plan(new_plan, dcfg, _goal_inputs(state, run["goal_id"]),
                                   data_class=data_class, home=home,
                                   previous_plan=previous)
    except DelegationError:
        return None
    with state.write_transaction():
        state.db.execute("UPDATE plans SET status='superseded' WHERE goal_id=? AND status='active'",
                         (run["goal_id"],))
        _store_plan(state, run["goal_id"], run["id"], normalized, now)
        # Remove unstarted old steps that are not in the new plan.
        new_ids = {step["id"] for step in normalized["steps"]}
        for step_id, row in steps.items():
            if row["status"] != "succeeded" and step_id not in new_ids:
                state.db.execute("UPDATE run_steps SET status='skipped',error_code='replaced' WHERE run_id=? AND step_id=?",
                                 (run["id"], step_id))
        state.db.execute("""INSERT INTO run_adjustments(run_id,revision,reason,facts,budget_impact,created)
            VALUES (?,?,?,?,?,?)""", (
            run["id"], normalized["revision"], error_code,
            json.dumps(facts, ensure_ascii=False),
            json.dumps({"revisions": 1, "model_calls": 1, "requests": 1}), now))
        state.db.execute("UPDATE runs SET plan_revision=?,updated=? WHERE id=?",
                         (normalized["revision"], now, run["id"]))
    return normalized


def _update_baseline(state, run: dict, final: dict, coverage: str, now: float):
    """Return diff vs previous baseline for periodic runs and advance it safely."""
    if run.get("rule_id") is None:
        return None
    key = f"rule:{run['rule_id']}"
    if not isinstance(final, dict):
        return None
    if isinstance(final.get("conflicts"), list):
        current_items = final["conflicts"]
    elif isinstance(final.get("items"), list):
        current_items = final["items"]
    elif capabilities._http_observation(final):
        # A probe's status is itself the observed data. Response body and
        # variable timing are retained in the run, not used as health changes.
        current_items = [{"id": final["url"], "http_status": final["status"]}]
    else:
        # No collection is not an empty collection. Do not erase a baseline.
        return None

    def comparison(item):
        # Collection provenance is retained in the snapshot and evidence but
        # should not be mistaken for changes to the underlying business data.
        return {k: v for k, v in item.items()
                if k not in ("fetched_at", "retrieved_at", "observed_at")}

    def identity(item):
        ident = item.get("id")
        if ident is None:
            ident = item.get("start_utc")
        if ident is None:
            ident = item.get("key")
        if ident is None:
            ident = json.dumps(comparison(item), sort_keys=True, ensure_ascii=False)
        return str(ident)
    snapshot = json.dumps(current_items, ensure_ascii=False, sort_keys=True)
    row = state.db.execute("SELECT * FROM run_baselines WHERE key=?", (key,)).fetchone()
    previous_items = []
    if row is not None and row["snapshot"]:
        try:
            previous_items = json.loads(row["snapshot"])
        except ValueError:
            previous_items = []
    cur_map = {}
    for item in current_items:
        if isinstance(item, dict):
            cur_map[identity(item)] = item
    prev_map = {}
    for item in previous_items:
        if isinstance(item, dict):
            prev_map[identity(item)] = item
    added = [cur_map[k] for k in cur_map if k not in prev_map]
    removed = [prev_map[k] for k in prev_map if k not in cur_map]
    changed = [{"key": k, "before": prev_map[k], "after": cur_map[k]}
               for k in cur_map if k in prev_map and json.dumps(comparison(cur_map[k]), sort_keys=True, ensure_ascii=False)
               != json.dumps(comparison(prev_map[k]), sort_keys=True, ensure_ascii=False)]
    window_end = run.get("window_end")
    newer = row is None or window_end is None or row["window_end"] is None or window_end >= row["window_end"]
    diff = {"added": added, "removed": removed, "changed": changed,
            "changed_any": bool(added or removed or changed), "late": not newer}
    if coverage == "complete" and newer:
        with state.write_transaction():
            state.db.execute("""INSERT INTO run_baselines(key,snapshot,window_start,window_end,updated)
                VALUES (?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET snapshot=excluded.snapshot,
                window_start=excluded.window_start,window_end=excluded.window_end,updated=excluded.updated""",
                             (key, snapshot, run.get("window_start"), window_end, now))
    return diff


def execute_run(home: Path, state, job, timeout: int, *, config: dict,
                lock_fd: int | None = None, model_hook=None) -> bool:
    """Execute or resume one delegation run carried by a claimed task."""
    task_id = job["id"]
    run_id = job["run_id"] if "run_id" in job.keys() else None
    if run_id is None:
        return False
    now = time.time()
    try:
        dcfg = load_delegation_config(config, home)
    except ValueError:
        state.finish(task_id, "failed", error="Delegation configuration invalid.",
                     error_code="config")
        return True
    run = _load_run(state, run_id)
    if not dcfg.enabled:
        _finish_run(state, run, task_id, status="failed",
                    result=_result_contract(run, status="failed", steps=[], evidence=[],
                                            final=None, coverage="none",
                                            error_code="delegation_disabled", gaps=["disabled"]),
                    error_code="delegation_disabled", now=now)
        return True
    if run["status"] == "needs_review":
        _finish_run(state, run, task_id, status="failed",
                    result=_result_contract(run, status="failed", steps=[], evidence=[],
                                            final=None, coverage="none",
                                            error_code="needs_review", gaps=["needs_review"]),
                    error_code="needs_review", now=now)
        return True
    goal_row = state.db.execute("SELECT * FROM goals WHERE id=?", (run["goal_id"],)).fetchone()
    constraints = json.loads(goal_row["constraints"]) if goal_row and goal_row["constraints"] else {}
    data_class = constraints.get("data_class", "personal")
    deadline = _check_deadline(state, run, now)
    if now > deadline:
        _finish_run(state, run, task_id, status="failed",
                    result=_result_contract(run, status="failed", steps=[], evidence=[],
                                            final=None, coverage="none", error_code="timeout",
                                            gaps=["timeout"]),
                    error_code="timeout", now=now)
        return True
    # Planning (normal or periodic) happens here, inside the worker budget.
    plan_row = state.db.execute(
        "SELECT * FROM plans WHERE goal_id=? AND status='active' ORDER BY revision DESC LIMIT 1",
        (run["goal_id"],)).fetchone()
    if plan_row is None:
        try:
            if run.get("saved_plan_id") is not None:
                saved = state.db.execute("SELECT * FROM saved_plans WHERE id=?",
                                         (run["saved_plan_id"],)).fetchone()
                if saved is None:
                    raise DelegationError("unknown_plan", "Saved plan not found")
                plan = json.loads(saved["plan"])
                plan["revision"] = 1
            else:
                prompt = _planner_prompt(run["goal_text"], _goal_inputs(state, run["goal_id"]),
                                         dcfg, data_class=data_class)
                digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
                candidate, approval_id = _choose_route(
                    state, config, run, task_id, data_class, step_id="plan",
                    plan_revision=1, input_digest=digest, now=now, model_hook=model_hook)
                _charge(state, run_id, {"model_calls": 1, "requests": 1}, now)
                if getattr(candidate, "pricing", "unknown") == "paid":
                    plan_candidate, plan_approval = candidate, approval_id
                else:
                    # Free candidates are tried in order with trusted switching.
                    plan_candidate, plan_approval = None, None
                plan, _ = call_planner(
                    state, config, home, run_id=run_id, goal_text=run["goal_text"],
                    inputs=_goal_inputs(state, run["goal_id"]), delegation_config=dcfg,
                    data_class=data_class, revision=1, model_hook=model_hook, now=now,
                    candidate=plan_candidate, approval_id=plan_approval)
            normalized = validate_plan(plan, dcfg, _goal_inputs(state, run["goal_id"]),
                                       data_class=data_class, home=home)
        except ApprovalPending:
            with state.write_transaction():
                state.db.execute("UPDATE runs SET status='awaiting_approval',updated=? WHERE id=?",
                                 (now, run_id))
            return True
        except DelegationError as exc:
            result = _result_contract(run, status="failed", steps=[], evidence=[],
                                      final=None, coverage="none", error_code=exc.code,
                                      gaps=[exc.code])
            _finish_run(state, run, task_id, status="failed", result=result,
                        error_code=exc.code, now=now)
            return True
        except capabilities.CapabilityError as exc:
            result = _result_contract(run, status="failed", steps=[], evidence=[],
                                      final=None, coverage="none", error_code=exc.code,
                                      gaps=[exc.code])
            _finish_run(state, run, task_id, status="failed", result=result,
                        error_code=exc.code, now=now)
            return True
        with state.write_transaction():
            _store_plan(state, run["goal_id"], run_id, normalized, now)
            state.db.execute("UPDATE runs SET plan_revision=?,updated=? WHERE id=?",
                             (normalized["revision"], now, run_id))
        run["plan_revision"] = normalized["revision"]
        plan = normalized
    else:
        plan = json.loads(plan_row["plan"])
        run["plan_revision"] = plan_row["revision"]
    # Periodic intent: plan then create the rule, never execute steps now.
    if goal_row["intent"] == "periodic" and run.get("rule_id") is None:
        periodic_spec = _periodic_from_goal(state, run, goal_row)
        if periodic_spec is None:
            result = _result_contract(run, status="failed", steps=[], evidence=[],
                                      final=None, coverage="none",
                                      error_code="missing_schedule", gaps=["missing_schedule"])
            _finish_run(state, run, task_id, status="failed", result=result,
                        error_code="missing_schedule", now=now)
            return True
        rule = _insert_rule(state, run, plan, periodic_spec, now)
        text = (f"已创建周期规则 #{rule['id']}：时区 {rule['timezone']}，下次运行 "
                f"{_format_utc(rule['next_due'])}（{_format_local(rule['next_due'], rule['timezone'])}），"
                f"预算：每次最多 {json.loads(run['limits'])['max_model_calls']} 次模型调用、"
                f"{json.loads(run['limits'])['max_steps']} 步。暂停：vardnox rule pause {rule['id']}。")
        result = _result_contract(run, status="succeeded", steps=[], evidence=[],
                                  final=None, coverage="complete", error_code=None, gaps=[])
        result["plan_only"] = text
        result["rule_id"] = rule["id"]
        with state.write_transaction():
            state.db.execute("UPDATE runs SET rule_id=?,updated=? WHERE id=?", (rule["id"], now, run_id))
        _finish_run(state, run, task_id, status="succeeded", result=result, now=now)
        return True
    # Plan-only intent: return the plan without running steps.
    if goal_row["intent"] == "plan_only":
        text = json.dumps(plan, ensure_ascii=False, indent=2)
        result = _result_contract(run, status="succeeded", steps=[], evidence=[],
                                  final=None, coverage="complete", error_code=None, gaps=[],
                                  plan_only=text)
        _finish_run(state, run, task_id, status="succeeded", result=result, now=now)
        return True
    # Step execution loop.
    evidence: list[dict] = []
    final_output = None
    plan_steps = {step["id"]: step for step in plan["steps"]}
    initial_steps = _step_rows(state, run_id)
    for step_id in [step["id"] for step in topo_order(plan["steps"])]:
        previous_row = initial_steps.get(step_id)
        if previous_row and previous_row["status"] == "succeeded" and previous_row["result"]:
            try:
                previous_output = json.loads(previous_row["result"])
            except ValueError:
                continue
            evidence.extend(_collect_evidence(step_id, previous_output))
            final_output = previous_output
    step_summaries: list[dict] = []
    adjustments = [dict(row) for row in state.db.execute(
        "SELECT revision,reason,created FROM run_adjustments WHERE run_id=? ORDER BY id",
        (run_id,))]
    while True:
        now = time.time()
        if now > deadline:
            steps = _step_rows(state, run_id)
            result = _result_contract(run, status="failed", steps=step_summaries,
                                      evidence=evidence, final=final_output,
                                      coverage="partial" if evidence else "none",
                                      error_code="timeout",
                                      gaps=[sid for sid, r in steps.items() if r["status"] != "succeeded"],
                                      adjustments=adjustments)
            _finish_run(state, run, task_id, status="partial" if evidence else "failed",
                        result=result, error_code="timeout", now=now)
            return True
        plan, _ = _plan_for_run(state, run)
        steps = _step_rows(state, run_id)
        ordered = topo_order(plan["steps"])
        # Mark blocked steps whose dependency failed.
        changed = False
        for step in ordered:
            row = steps.get(step["id"])
            if row is None or row["status"] not in ("pending", "waiting_retry"):
                continue
            deps = json.loads(row["depends"] or "[]")
            if any(steps.get(dep, {}).get("status") in ("failed", "skipped") for dep in deps):
                with state.write_transaction():
                    state.db.execute("""UPDATE run_steps SET status='skipped',
                        error_code='dependency_failed',finished=? WHERE run_id=? AND step_id=?""",
                                     (now, run_id, step["id"]))
                changed = True
        if changed:
            continue
        # Choose the next runnable step in dependency order.
        next_step = None
        deferred_until = None
        for step in ordered:
            row = steps.get(step["id"])
            if row is None or row["status"] in ("succeeded", "skipped", "failed"):
                continue
            deps = json.loads(row["depends"] or "[]")
            if any(steps.get(dep, {}).get("status") != "succeeded" for dep in deps):
                continue
            if row["status"] == "waiting_retry" and row["next_attempt_at"] and row["next_attempt_at"] > now:
                deferred_until = row["next_attempt_at"] if deferred_until is None else min(
                    deferred_until, row["next_attempt_at"])
                continue
            next_step = step
            break
        if next_step is None:
            pending = [sid for sid, row in steps.items()
                       if row["status"] in ("pending", "waiting_retry", "running")]
            if pending and deferred_until is not None:
                # Release the worker until the backoff expires.
                with state.write_transaction():
                    state.db.execute("UPDATE runs SET status='waiting',updated=? WHERE id=?",
                                     (now, run_id))
                    state.db.execute("""UPDATE tasks SET status='queued',started=NULL,due=?
                        WHERE id=? AND status='running'""", (deferred_until, task_id))
                return True
            # No runnable step left: evaluate completion.
            failed = [sid for sid, row in steps.items() if row["status"] not in ("succeeded", "skipped")]
            if not failed:
                final_output = None
                for step in reversed(ordered):
                    row = steps.get(step["id"])
                    if row and row["status"] == "succeeded":
                        try:
                            final_output = json.loads(row["result"])
                        except (ValueError, TypeError):
                            final_output = None
                        break
                checks = plan.get("checks", [])
                unmet = capabilities.evaluate_checks(checks, _goal_inputs(state, run["goal_id"]),
                                                     {sid: json.loads(row["result"])
                                                      for sid, row in steps.items()
                                                      if row["status"] == "succeeded" and row["result"]},
                                                     evidence, final_output or {})
                if unmet:
                    new_plan = _apply_adjustment(
                        state, config, home, run, dcfg, plan, steps,
                        {"step_id": None}, "checks_failed", evidence, data_class,
                        model_hook, now)
                    if new_plan is not None:
                        plan = new_plan
                        continue
                    result = _result_contract(
                        run, status="failed", steps=_step_summaries_from(steps),
                        evidence=evidence, final=final_output,
                        coverage="partial" if evidence else "none",
                        error_code="checks_failed", gaps=[f"check:{item}" for item in unmet],
                        adjustments=adjustments)
                    _finish_run(state, run, task_id, status="failed",
                                result=result, error_code="checks_failed", now=now)
                    return True
                diff = _update_baseline(state, run, final_output, "complete", now)
                result = _result_contract(
                    run, status="succeeded", steps=_step_summaries_from(steps),
                    evidence=evidence, final=final_output, coverage="complete",
                    error_code=None, gaps=[], diff=diff, adjustments=adjustments)
                if run.get("rule_id") is not None:
                    result["notify_changes_only"] = True
                _finish_run(state, run, task_id, status="succeeded", result=result, now=now)
                return True
            # Failed steps remain: attempt adjustment or finish with partial.
            failed_id = failed[0]
            failed_row = steps[failed_id]
            error_code = failed_row["error_code"] or "step_failed"
            new_plan = _apply_adjustment(
                state, config, home, run, dcfg, plan, steps, failed_row, error_code,
                evidence, data_class, model_hook, now)
            if new_plan is not None:
                plan = new_plan
                continue
            result = _result_contract(
                run, status="partial" if evidence else "failed",
                steps=_step_summaries_from(steps), evidence=evidence, final=final_output,
                coverage="partial" if evidence else "none", error_code=error_code,
                gaps=[sid for sid, row in steps.items() if row["status"] != "succeeded"],
                adjustments=adjustments)
            _finish_run(state, run, task_id, status="partial" if evidence else "failed",
                        result=result, error_code=error_code, now=now)
            return True
        step_id = next_step["id"]
        row = steps[step_id]
        if row["status"] == "pending" and row["attempts"] == 0:
            try:
                _charge(state, run_id, {"steps": 1}, now)
            except DelegationError as exc:
                result = _result_contract(
                    run, status="partial" if evidence else "failed",
                    steps=_step_summaries_from(steps), evidence=evidence, final=final_output,
                    coverage="partial" if evidence else "none", error_code=exc.code,
                    gaps=[sid for sid, r in steps.items() if r["status"] != "succeeded"],
                    adjustments=adjustments)
                _finish_run(state, run, task_id, status="partial" if evidence else "failed",
                            result=result, error_code=exc.code, now=now)
                return True
        attempt_no = row["attempts"] + 1
        with state.write_transaction():
            state.db.execute("""UPDATE run_steps SET status='running',attempts=?,started=COALESCE(started,?),
                next_attempt_at=NULL WHERE run_id=? AND step_id=?""", (attempt_no, now, run_id, step_id))
        step_args = json.loads(row["input"] or "{}")
        step_def = {"id": step_id, "cap": row["cap"], **step_args}
        goal_inputs = _goal_inputs(state, run["goal_id"])
        limits = json.loads(run["limits"])
        used = json.loads(run["used"])
        remaining_bytes = max(0, limits.get("max_bytes", 0) - used.get("bytes", 0))
        remaining_time = max(1, min(int(timeout), int(deadline - now) if deadline else timeout))
        ctx = capabilities.Context(
            home=home, run_id=run_id, allowed_roots=[Path(p) for p in dcfg.allowed_roots],
            goal_inputs=goal_inputs, max_bytes=remaining_bytes,
            model_call=_make_model_call(state, config, home, run, step_id, dcfg, data_class,
                                        remaining_time, model_hook=model_hook, now=now),
            now=time.time(), allow_network=dcfg.allow_network,
            publish_endpoints=dcfg.publish_endpoints,
            web_endpoints=dcfg.web_endpoints,
            browser=_browser_config(config), lock_fd=lock_fd, state=state, config=config)
        for sid, previous_row in steps.items():
            if previous_row["status"] == "succeeded" and previous_row["result"]:
                try:
                    ctx.step_outputs[sid] = json.loads(previous_row["result"])
                    ctx.step_capabilities[sid] = previous_row["cap"]
                except ValueError:
                    pass
        try:
            from . import isolation
            iso = isolation.load_isolation_config(config)
            if iso.enabled and step_def["cap"] not in ("model.analyze@1", "web.browse@1",
                                                       "state.models@1"):
                output, used_bytes = isolation.run_step(
                    iso, run_id=run_id, step=step_def, goal_inputs=goal_inputs,
                    step_outputs=ctx.step_outputs, step_capabilities=ctx.step_capabilities,
                    allowed_roots=[Path(p) for p in dcfg.allowed_roots],
                    max_bytes=remaining_bytes, allow_network=dcfg.allow_network,
                    publish_endpoints=dcfg.publish_endpoints,
                    web_endpoints=dcfg.web_endpoints, timeout=remaining_time)
                ctx.used_bytes = used_bytes
            else:
                output = capabilities.execute_step(ctx, step_def)
            items_used = _count_items(output)
            remaining_items = max(0, limits.get("max_items", 0) - used.get("items", 0))
            if items_used > remaining_items:
                raise capabilities.CapabilityError("budget_exhausted", "Item budget exceeded")
            _charge(state, run_id, {"bytes": ctx.used_bytes, "items": items_used}, time.time())
        except ApprovalPending:
            with state.write_transaction():
                state.db.execute("""UPDATE run_steps SET status='pending'
                    WHERE run_id=? AND step_id=?""", (run_id, step_id))
                state.db.execute("UPDATE runs SET status='awaiting_approval',updated=? WHERE id=?",
                                 (time.time(), run_id))
            return True
        except Exception as exc:
            error_code, retryable = _error_code(exc)
            now2 = time.time()
            retry_after = getattr(exc, "retry_after", None)
            if retryable and attempt_no < MAX_RETRIES:
                delay = dcfg.retry_delays[min(attempt_no - 1, len(dcfg.retry_delays) - 1)]
                if isinstance(retry_after, int) and retry_after > delay:
                    delay = retry_after
                next_at = now2 + delay
                if next_at <= deadline:
                    with state.write_transaction():
                        state.db.execute("""UPDATE run_steps SET status='waiting_retry',
                            error_code=?,next_attempt_at=? WHERE run_id=? AND step_id=?""",
                                         (error_code, next_at, run_id, step_id))
                    continue
            with state.write_transaction():
                state.db.execute("""UPDATE run_steps SET status='failed',error_code=?,
                    finished=? WHERE run_id=? AND step_id=?""", (error_code, now2, run_id, step_id))
            continue
        now2 = time.time()
        with state.write_transaction():
            state.db.execute("""UPDATE run_steps SET status='succeeded',result=?,effect=?,
                finished=? WHERE run_id=? AND step_id=?""", (
                json.dumps(output, ensure_ascii=False),
                "write" if row["cap"].startswith(("report.", "publish.package", "publish.preflight"))
                else "read",
                now2, run_id, step_id))
        evidence.extend(_collect_evidence(step_id, output))
        final_output = output


def _step_summaries_from(steps: dict[str, dict]) -> list[dict]:
    summaries = []
    for step_id, row in steps.items():
        summaries.append({
            "id": step_id, "cap": row["cap"], "status": row["status"],
            "attempts": row["attempts"], "error_code": row["error_code"],
        })
    return summaries


def _periodic_from_goal(state, run: dict, goal_row) -> dict | None:
    try:
        text = goal_row["request_text"]
        periodic = parse_periodic(text, "UTC")
    except DelegationError:
        return None
    periodic["inputs"] = _goal_inputs(state, run["goal_id"])
    periodic["limits"] = json.loads(run["limits"])
    periodic["notify"] = "changes" if "变化" in text or "只把变化" in text else "always"
    return periodic


def _insert_rule(state, run: dict, plan: dict, spec: dict, now: float) -> dict:
    next_due = next_due_tz(spec["kind"], spec["spec"], spec["timezone"], now,
                           next_after=spec.get("next_after"))
    with state.write_transaction():
        cur = state.db.execute("""INSERT INTO delegation_rules
            (owner,binding,saved_plan_id,goal_text,plan,timezone,kind,spec,enabled,
             notify_conditions,limits,inputs,version,next_due,created,updated)
            VALUES (?,?,?,?,?,?,?,?,1,?,?,?,1,?,?,?)""", (
            run["owner"], run["binding"], run.get("saved_plan_id"), run["goal_text"],
            json.dumps(plan, ensure_ascii=False), spec["timezone"], spec["kind"], spec["spec"],
            spec.get("notify", "always"), json.dumps(spec.get("limits", {}), ensure_ascii=False),
            json.dumps(spec.get("inputs", {}), ensure_ascii=False), next_due, now, now))
        rule_id = cur.lastrowid
        state.db.execute("UPDATE runs SET rule_id=? WHERE id=?", (rule_id, run["id"]))
    return {"id": rule_id, "timezone": spec["timezone"], "next_due": next_due,
            "kind": spec["kind"], "spec": spec["spec"]}


def _format_utc(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _format_local(stamp: float, tz_name: str) -> str:
    try:
        return datetime.fromtimestamp(stamp, timezone.utc).astimezone(
            ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return _format_utc(stamp)


# ---------------------------------------------------------------------------
# Saved plans, rules and triggers


def save_run_as_plan(state, run_id: int, owner: str, name: str | None = None) -> dict:
    now = time.time()
    run = state.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if run is None or run["owner"] != owner:
        raise DelegationError("unknown_run", "Run not found")
    if run["status"] not in ("succeeded",):
        raise DelegationError("not_successful", "Only a successful run can be saved")
    plan_row = state.db.execute("""SELECT * FROM plans WHERE goal_id=? AND status='active'
        ORDER BY revision DESC LIMIT 1""", (run["goal_id"],)).fetchone()
    if plan_row is None:
        raise DelegationError("missing_plan", "No active plan")
    plan = json.loads(plan_row["plan"])
    inputs = _goal_inputs(state, run["goal_id"])
    with state.write_transaction():
        cur = state.db.execute("""INSERT INTO saved_plans
            (owner,name,goal_text,plan,params,version,created,updated)
            VALUES (?,?,?,?,?,1,?,?)""", (
            owner, name or run["goal_text"][:60], run["goal_text"],
            json.dumps(plan, ensure_ascii=False), json.dumps(sorted(inputs), ensure_ascii=False),
            now, now))
        saved_id = cur.lastrowid
    return {"saved_plan_id": saved_id, "name": name or run["goal_text"][:60]}


def create_rule_from_saved_plan(state, owner: str, binding, saved_plan_id: int,
                                periodic: dict, *, limits: dict | None = None,
                                notify: str = "changes", now: float | None = None) -> dict:
    now = time.time() if now is None else now
    saved = state.db.execute("SELECT * FROM saved_plans WHERE id=? AND owner=?",
                             (saved_plan_id, owner)).fetchone()
    if saved is None:
        raise DelegationError("unknown_plan", "Saved plan not found")
    next_due = next_due_tz(periodic["kind"], periodic["spec"], periodic["timezone"], now,
                           next_after=periodic.get("next_after"))
    with state.write_transaction():
        # Duplicate explicit request must create only one rule.
        existing = state.db.execute("""SELECT * FROM delegation_rules WHERE owner=? AND binding=?
            AND saved_plan_id=? AND kind=? AND spec=? AND timezone=? AND enabled=1""",
                                    (owner, _binding_key(binding), saved_plan_id,
                                     periodic["kind"], periodic["spec"], periodic["timezone"])).fetchone()
        if existing is not None:
            return {"id": existing["id"], "timezone": existing["timezone"],
                    "next_due": existing["next_due"], "reused": True}
        cur = state.db.execute("""INSERT INTO delegation_rules
            (owner,binding,saved_plan_id,goal_text,plan,timezone,kind,spec,enabled,
             notify_conditions,limits,inputs,version,next_due,created,updated)
            VALUES (?,?,?,?,?,?,?,?,1,?,?,?,1,?,?,?)""", (
            owner, _binding_key(binding), saved_plan_id, saved["goal_text"], saved["plan"],
            periodic["timezone"], periodic["kind"], periodic["spec"], notify,
            json.dumps(limits or {}), json.dumps([]), next_due, now, now))
        rule_id = cur.lastrowid
    return {"id": rule_id, "timezone": periodic["timezone"], "next_due": next_due,
            "reused": False}


def materialize_rules(state, config: dict, home: Path, now: float) -> list[int]:
    """Create due runs for enabled delegation rules; paused rules never run."""
    try:
        dcfg = load_delegation_config(config, home)
    except ValueError:
        return []
    if not dcfg.enabled or state.role == "research":
        return []
    created = []
    rows = state.db.execute("""SELECT * FROM delegation_rules WHERE enabled=1 AND next_due<=?
        ORDER BY next_due,id""", (now,)).fetchall()
    for rule in rows:
        rule = dict(rule)
        # Catch up missed windows in order, capped to avoid unbounded bursts.
        for _ in range(50):
            if rule["next_due"] > now:
                break
            window = rule["next_due"]
            try:
                inputs = json.loads(rule["inputs"] or "{}")
                plan = json.loads(rule["plan"]) if rule["plan"] else None
                overrides = json.loads(rule["limits"] or "{}")
                owner = rule["owner"]
                binding = rule["binding"]
                # Build a temporary config snapshot so submit_goal validates plans.
                result = submit_goal(
                    state, config, home, owner=owner, binding=binding, channel=None,
                    thread_ts=None, request_text=rule["goal_text"], goal_text=rule["goal_text"],
                    intent="execute", inputs=inputs, data_class="personal",
                    window_start=window, window_end=window, saved_plan_id=rule["saved_plan_id"],
                    explicit_plan=plan, limits_overrides=overrides, rule_id=rule["id"],
                    now=now, create_task=True)
                created.append(result["run_id"])
                if result.get("task_id"):
                    state.db.execute("""UPDATE runs SET rule_id=COALESCE(rule_id,?),
                        rule_version=COALESCE(rule_version,?),trigger_kind='schedule'
                        WHERE id=?""", (rule["id"], rule["version"], result["run_id"]))
            except Exception:
                # A broken rule is paused with its reason recorded instead of
                # silently skipping the window.
                with state.write_transaction():
                    state.db.execute("""UPDATE delegation_rules SET enabled=0,
                        last_window=? WHERE id=?""", (str(window), rule["id"]))
                break
            try:
                next_due = next_due_tz(rule["kind"], rule["spec"], rule["timezone"], window)
            except DelegationError:
                with state.write_transaction():
                    state.db.execute("UPDATE delegation_rules SET enabled=0 WHERE id=?",
                                     (rule["id"],))
                break
            with state.write_transaction():
                state.db.execute("""UPDATE delegation_rules SET next_due=?,last_window=?,
                    updated=? WHERE id=? AND version=?""", (next_due, str(window), now,
                                                            rule["id"], rule["version"]))
            rule["next_due"] = next_due
    return created


def recover_runs(state) -> None:
    """Resume safe delegation runs after a restart; freeze uncertain model work."""
    now = time.time()
    quota.recover_inflight(state, now)
    role_clause, role_args = state.role_clause("t.")
    rows = state.db.execute("""SELECT t.id AS task_id,r.* FROM tasks t JOIN runs r ON r.id=t.run_id
        WHERE t.status='interrupted'""" + role_clause, role_args).fetchall()
    for row in rows:
        run = dict(row)
        steps = _step_rows(state, run["id"])
        uncertain = any(row_step["status"] == "running" and row_step["cap"].startswith("model.")
                        for row_step in steps.values())
        if uncertain:
            with state.write_transaction():
                state.db.execute("UPDATE runs SET status='needs_review',updated=? WHERE id=?",
                                 (now, run["id"]))
            continue
        with state.write_transaction():
            state.db.execute("""UPDATE run_steps SET status='pending',started=NULL
                WHERE run_id=? AND status='running'""", (run["id"],))
            state.db.execute("""UPDATE tasks SET status='queued',started=NULL,finished=NULL,
                error=NULL,error_code=NULL,due=? WHERE id=?""", (now, run["task_id"]))
            state.db.execute("UPDATE runs SET status='queued',updated=? WHERE id=?",
                             (now, run["id"]))


def find_needs_input_goal(state, binding: str, owner: str, channel: str | None):
    row = state.db.execute("""SELECT * FROM goals WHERE binding=? AND owner=? AND status='needs_input'
        AND channel IS ? ORDER BY id DESC LIMIT 1""", (binding, owner, channel)).fetchone()
    return dict(row) if row else None


def resume_needs_input(state, config: dict, home: Path, goal: dict, new_inputs: dict,
                       *, now: float | None = None, model_hook=None) -> dict:
    now = time.time() if now is None else now
    existing = _goal_inputs(state, goal["id"])
    merged = {**existing, **new_inputs}
    run = state.db.execute("SELECT * FROM runs WHERE goal_id=? ORDER BY id DESC LIMIT 1",
                           (goal["id"],)).fetchone()
    if run is None:
        raise DelegationError("unknown_run", "Missing run")
    with state.write_transaction():
        state.db.execute("UPDATE goals SET inputs=?,status='planning',updated=? WHERE id=?",
                         (json.dumps(merged, ensure_ascii=False), now, goal["id"]))
        state.db.execute("UPDATE runs SET status='queued',updated=? WHERE id=?",
                         (now, run["id"]))
        task_id = run["task_id"]
        if task_id is None:
            task_id = state.enqueue(goal["goal_text"], now)
            state.db.execute("UPDATE tasks SET run_id=? WHERE id=?", (run["id"], task_id))
            state.db.execute("UPDATE runs SET task_id=? WHERE id=?", (task_id, run["id"]))
        else:
            state.db.execute("""UPDATE tasks SET status='queued',finished=NULL,result=NULL,
                error=NULL,error_code=NULL,started=NULL,due=? WHERE id=?""", (now, task_id))
        state.db.execute("UPDATE goals SET status='planned' WHERE id=?", (goal["id"],))
    return {"run_id": run["id"], "goal_id": goal["id"], "task_id": task_id, "status": "queued"}


def rule_action(state, rule_id: int, action: str, *, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    row = state.db.execute("SELECT * FROM delegation_rules WHERE id=?", (rule_id,)).fetchone()
    if row is None:
        raise DelegationError("unknown_rule", "Rule not found")
    row = dict(row)
    if action == "pause":
        with state.write_transaction():
            state.db.execute("UPDATE delegation_rules SET enabled=0,updated=? WHERE id=?",
                             (now, rule_id))
        return {"id": rule_id, "enabled": False}
    if action == "resume":
        next_due = next_due_tz(row["kind"], row["spec"], row["timezone"], now)
        with state.write_transaction():
            state.db.execute("UPDATE delegation_rules SET enabled=1,next_due=?,updated=? WHERE id=?",
                             (next_due, now, rule_id))
        return {"id": rule_id, "enabled": True, "next_due": next_due}
    if action == "remove":
        with state.write_transaction():
            state.db.execute("DELETE FROM delegation_rules WHERE id=?", (rule_id,))
        return {"id": rule_id, "removed": True}
    raise DelegationError("invalid_action", "Unknown rule action")
