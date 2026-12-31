"""Versioned built-in capability catalog and deterministic step handlers.

A capability describes what an approved step may do; it never encodes a
business task. Model output can only reference catalog entries and typed
inputs. Every handler validates its own input again at execution time and
enforces path, size, data-class and effect limits.
"""

from dataclasses import dataclass
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class CapabilityError(RuntimeError):
    def __init__(self, code: str, message: str, *, retryable: bool = False):
        self.code = code
        self.retryable = retryable
        super().__init__(message)


@dataclass(frozen=True)
class Capability:
    id: str
    effect: str          # read | compute | local_write | model | network
    data_classes: tuple[str, ...]
    timeout: int
    cost: str            # free | model
    idempotent: bool
    fields: dict         # field name -> (types...,)
    required: tuple[str, ...]
    description: str


def _types(*items):
    return items


CATALOG: dict[str, Capability] = {
    "file.read@1": Capability(
        "file.read@1", "read", ("personal", "public"), 10, "free", True,
        {"path": _types(str), "ref": _types(str), "input": _types(str)},
        (),
        "Read a UTF-8 regular file under an approved root; returns digest and text.",
    ),
    "schedule.parse@1": Capability(
        "schedule.parse@1", "compute", ("personal", "public"), 10, "free", True,
        {"text": _types(str), "source": _types(str), "default_zone": _types(str)},
        ("text",),
        "Parse schedule lines or JSON into labelled UTC intervals with sources.",
    ),
    "time.normalize@1": Capability(
        "time.normalize@1", "compute", ("personal", "public"), 10, "free", True,
        {"items": _types(list), "inputs": _types(list), "zone": _types(str)},
        (),
        "Normalize interval items to UTC and one display timezone.",
    ),
    "interval.intersect@1": Capability(
        "interval.intersect@1", "compute", ("personal", "public"), 10, "free", True,
        {"items": _types(list), "input": _types(str), "inputs": _types(list)},
        (),
        "Find half-open [start, end) overlaps among normalized intervals.",
    ),
    "report.render@1": Capability(
        "report.render@1", "local_write", ("personal", "public"), 10, "free", True,
        {"items": _types(list), "conflicts": _types(list), "title": _types(str),
         "include_source": _types(bool)},
        (),
        "Write a markdown report into this run's dedicated output directory.",
    ),
    "data.diff@1": Capability(
        "data.diff@1", "compute", ("personal", "public"), 10, "free", True,
        {"current": _types(list), "previous": _types(list), "key": _types(str)},
        ("current", "previous"),
        "Compare two item lists by a stable business key and report changes.",
    ),
    "data.dedupe@1": Capability(
        "data.dedupe@1", "compute", ("personal", "public"), 10, "free", True,
        {"items": _types(list), "key_fields": _types(list), "alias_evidence": _types(list)},
        ("items",),
        "Canonicalize URLs; merge distinct paths only with alias_evidence (list of successful web.fetch step refs proving permanent same-origin redirects). Retain sources.",
    ),
    "rules.reconcile@1": Capability(
        "rules.reconcile@1", "compute", ("personal", "public"), 10, "free", True,
        {"evidence": _types(str), "items": _types(list)}, ("evidence", "items"),
        "Compare model rule claims to original evidence supplied as ref:name; report exact quote matches, scope, gaps and possible conflicts, never grant publication permission.",
    ),
    "json.parse@1": Capability(
        "json.parse@1", "compute", ("personal", "public"), 10, "free", True,
        {"text": _types(str), "field": _types(str)},
        ("text",),
        "Parse a JSON list (or a named field) into items for comparison.",
    ),
    "list.merge@1": Capability(
        "list.merge@1", "compute", ("personal", "public"), 10, "free", True,
        {"inputs": _types(list)},
        ("inputs",),
        "Concatenate several item lists (step/ref references or inline lists) in order.",
    ),
    "list.filter@1": Capability(
        "list.filter@1", "compute", ("personal", "public"), 10, "free", True,
        {"items": _types(list), "field": _types(str), "equals": _types(object),
         "not_equals": _types(object), "exists": _types(bool), "not_exists": _types(bool),
         "in": _types(list), "not_in": _types(list), "contains": _types(str)},
        ("items", "field"),
        "Keep items matching all given field conditions (equals/exists/in/contains...).",
    ),
    "list.sort@1": Capability(
        "list.sort@1", "compute", ("personal", "public"), 10, "free", True,
        {"items": _types(list), "field": _types(str), "order": _types(str)},
        ("items", "field"),
        "Stable sort of items by one field; missing values are placed last.",
    ),
    "list.limit@1": Capability(
        "list.limit@1", "compute", ("personal", "public"), 10, "free", True,
        {"items": _types(list), "count": _types(int), "from": _types(str)},
        ("items", "count"),
        "Take the first or last N items.",
    ),
    "number.threshold@1": Capability(
        "number.threshold@1", "compute", ("personal", "public"), 10, "free", True,
        {"items": _types(list), "value_field": _types(str), "threshold": _types(int, float),
         "threshold_field": _types(str), "operator": _types(str), "baseline_field": _types(str)},
        ("items",),
        "Compare numeric values with a threshold (le/lt/ge/gt/eq/ne); missing values stay unknown.",
    ),
    "content.check@1": Capability(
        "content.check@1", "compute", ("personal", "public"), 10, "free", True,
        {"text": _types(str), "must_contain": _types(list), "must_not_contain": _types(list)},
        ("text",),
        "Check that text contains required markers and none of the forbidden markers.",
    ),
    "links.screen@1": Capability(
        "links.screen@1", "compute", ("personal", "public"), 10, "free", True,
        {"links": _types(list), "base_url": _types(str)},
        ("links",),
        "Classify extracted links as external or write-like (login/delete/upload/...) for review.",
    ),
    "state.models@1": Capability(
        "state.models@1", "read", ("personal", "public"), 10, "free", True,
        {},
        (),
        "Read-only snapshot of configured model candidates, cooldowns and last attempts.",
    ),
    "model.analyze@1": Capability(
        "model.analyze@1", "model", ("personal", "public"), 120, "model", True,
        {"prompt": _types(str), "input": _types(str, list, dict)},
        ("prompt",),
        "Send a bounded prompt and optional structured input through the controlled model route.",
    ),
    "publish.time@1": Capability(
        "publish.time@1", "compute", ("personal", "public"), 10, "free", True,
        {"local": _types(str), "timezone": _types(str), "now": _types(str, int, float)},
        ("local",),
        "Validate a scheduled local time with timezone/DST checks; never reschedules.",
    ),
    "publish.media@1": Capability(
        "publish.media@1", "read", ("personal", "public"), 20, "free", True,
        {"items": _types(list), "platform": _types(str), "rules": _types(str, dict)},
        ("items",),
        "Read and verify media files by actual bytes, type and optional platform rules.",
    ),
    "publish.package@1": Capability(
        "publish.package@1", "local_write", ("personal", "public"), 30, "free", True,
        {"manuscript": _types(str), "platform": _types(str), "account": _types(str),
         "manuscript_id": _types(str), "version": _types(str), "title": _types(str),
         "media": _types(list), "scheduled_local": _types(str), "timezone": _types(str),
         "rules": _types(str, dict), "rules_version": _types(str),
         "now": _types(str, int, float)},
        ("manuscript", "platform", "account", "scheduled_local", "timezone"),
        "Build a local read-only manuscript package; original file is never modified.",
    ),
    "publish.preflight@1": Capability(
        "publish.preflight@1", "local_write", ("personal", "public"), 20, "free", True,
        {"package": _types(str, dict), "rules": _types(str, dict),
         "rules_version": _types(str)},
        ("package",),
        "Run a versioned read-only preflight bound to content and rules snapshots.",
    ),
    "publish.reconcile@1": Capability(
        "publish.reconcile@1", "read", ("personal", "public"), 30, "free", True,
        {"planned": _types(str, list, dict), "remote": _types(str, list, dict),
         "endpoint": _types(str), "fetched_at": _types(str),
         "now": _types(str, int, float)},
        ("planned",),
        "Match planned items against read-only remote records; never writes or resends.",
    ),
    "web.fetch@1": Capability(
        "web.fetch@1", "network", ("personal", "public"), 20, "free", True,
        {"url": _types(str)},
        ("url",),
        "Read one public HTTPS page or API (or an approved origin) with bounded size and redirects.",
    ),
    "web.browse@1": Capability(
        "web.browse@1", "network", ("personal", "public"), 60, "free", True,
        {"url": _types(str)},
        ("url",),
        "Open one page in the controlled browser with JavaScript executed and return rendered text.",
    ),
}

CAPABILITY_ID = re.compile(r"^[a-z][a-z0-9_.-]{0,40}@[1-9][0-9]*$")
STEP_KEYS = {"id", "cap"} | {
    key for cap in CATALOG.values() for key in cap.fields
}
CHECK_NAMES = {"both_inputs_covered", "source_reference_per_item", "nonempty_result"}


def catalog_description() -> list[dict]:
    return [
        {"id": cap.id, "effect": cap.effect, "data_classes": list(cap.data_classes),
         "cost": cap.cost, "description": cap.description}
        for cap in CATALOG.values()
    ]


def validate_step_shape(step) -> tuple[str, Capability]:
    if not isinstance(step, dict):
        raise CapabilityError("invalid_plan", "Step must be an object")
    unknown = set(step) - STEP_KEYS
    if unknown:
        raise CapabilityError("invalid_plan", f"Step has unsupported keys: {sorted(unknown)}")
    cap_id = step.get("cap")
    if not isinstance(cap_id, str) or cap_id not in CATALOG:
        raise CapabilityError("unknown_capability", "Unknown or disabled capability")
    cap = CATALOG[cap_id]
    step_id = step.get("id")
    if not isinstance(step_id, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", step_id):
        raise CapabilityError("invalid_plan", "Step id must be a short identifier")
    args = {k: v for k, v in step.items() if k not in ("id", "cap")}
    unknown = set(args) - set(cap.fields)
    if unknown:
        raise CapabilityError("invalid_plan", f"Step {step_id} has unsupported inputs")
    for key, types in cap.fields.items():
        if key in args and not isinstance(args[key], types):
            value = args[key]
            if not (isinstance(value, str) and (value.startswith("ref:") or value.startswith("step:"))):
                raise CapabilityError("invalid_plan", f"Step {step_id} input {key} has wrong type")
    for key in cap.required:
        if key not in args:
            raise CapabilityError("invalid_plan", f"Step {step_id} missing input {key}")
    return cap_id, cap


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _resolve_ref(value, goal_inputs: dict, step_outputs: dict):
    if isinstance(value, str) and value.startswith("ref:"):
        name = value[4:]
        if name not in goal_inputs:
            raise CapabilityError("missing_input", f"Unknown goal input reference: {name}")
        return goal_inputs[name], name
    if isinstance(value, str) and value.startswith("step:"):
        name = value[5:]
        if name not in step_outputs:
            raise CapabilityError("missing_dependency", f"Step output not available: {name}")
        return step_outputs[name], None
    return value, None


class Context:
    def __init__(self, *, home: Path, run_id: int, allowed_roots: list[Path],
                 goal_inputs: dict, max_bytes: int, model_call=None, fetch=None,
                 now: float | None = None, allow_network: bool = False,
                 publish_endpoints: tuple[str, ...] = (),
                 web_endpoints: tuple[str, ...] = (),
                 browser=None, lock_fd: int | None = None, state=None, config: dict | None = None):
        self.home = home
        self.run_id = run_id
        self.allowed_roots = [Path(root).resolve() for root in allowed_roots]
        self.goal_inputs = goal_inputs
        self.max_bytes = max_bytes
        self.model_call = model_call
        self.fetch = fetch
        self.now = now
        self.allow_network = allow_network
        self.publish_endpoints = tuple(publish_endpoints)
        self.web_endpoints = tuple(web_endpoints)
        self.browser = browser
        self.lock_fd = lock_fd
        self.state = state
        self.config = config
        self.used_bytes = 0
        self.run_dir = home / "runtime/delegation" / str(run_id)
        self.step_outputs: dict = {}
        self.step_capabilities: dict = {}

    def resolve_path(self, raw: str) -> Path:
        if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
            raise CapabilityError("invalid_path", "Path must be a nonempty string")
        candidate = Path(raw)
        if not candidate.is_absolute():
            # Relative paths are resolved against the first approved root.
            if not self.allowed_roots:
                raise CapabilityError("path_not_allowed", "No approved root configured")
            candidate = self.allowed_roots[0] / candidate
        # Reject symlinks anywhere along the final component and verify the
        # resolved path stays under an approved root.
        if candidate.is_symlink():
            raise CapabilityError("path_not_allowed", "Symbolic links are not allowed")
        resolved = candidate.resolve()
        if not any(resolved == root or root in resolved.parents for root in self.allowed_roots):
            raise CapabilityError("path_not_allowed", "Path is outside approved roots")
        if not resolved.exists() or not resolved.is_file():
            raise CapabilityError("file_unavailable", "File missing or not a regular file",
                                  retryable=True)
        if resolved.is_symlink():
            raise CapabilityError("path_not_allowed", "Symbolic links are not allowed")
        return resolved

    def charge_bytes(self, size: int) -> None:
        if self.used_bytes + size > self.max_bytes:
            raise CapabilityError("budget_exhausted", "Byte budget exceeded")
        self.used_bytes += size


def _file_read(ctx: Context, args: dict) -> dict:
    ref_name = None
    if "ref" in args:
        raw, ref_name = _resolve_ref(args["ref"], ctx.goal_inputs, ctx.step_outputs)
        if not isinstance(raw, str):
            raise CapabilityError("invalid_input", "Input reference must resolve to a path")
    elif "path" in args:
        raw = args["path"]
        if isinstance(raw, str) and raw.startswith("ref:"):
            raw, ref_name = _resolve_ref(raw, ctx.goal_inputs, ctx.step_outputs)
    elif "input" in args:
        raw = args["input"]
        if isinstance(raw, str) and raw.startswith("ref:"):
            raw, ref_name = _resolve_ref(raw, ctx.goal_inputs, ctx.step_outputs)
        elif isinstance(raw, str) and raw.startswith("step:"):
            raw, _ = _resolve_ref(raw, ctx.goal_inputs, ctx.step_outputs)
            if isinstance(raw, dict) and "text" in raw:
                raw = raw["text"]
        if not isinstance(raw, str):
            raise CapabilityError("invalid_input", "Input reference must resolve to a path")
    else:
        raise CapabilityError("invalid_input", "file.read requires path or ref")
    path = ctx.resolve_path(raw)
    if path.stat().st_size > ctx.max_bytes:
        raise CapabilityError("budget_exhausted", "File exceeds byte budget")
    data = path.read_bytes()
    ctx.charge_bytes(len(data))
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise CapabilityError("unsupported_format", "File is not valid UTF-8 text") from None
    return {
        "path": str(path.name), "sha256": _sha(data), "bytes": len(data), "text": text,
        "lines": len(text.splitlines()), "source_ref": ref_name or str(path.name),
        "observed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise CapabilityError("invalid_timezone", "Unknown timezone") from None


def _parse_clock(value: str, date_hint: str | None, zone_name: str) -> datetime:
    zone = _zone(zone_name)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?(Z|[+-]\d{2}:\d{2})?", value):
        text = value.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=zone)
        return parsed.astimezone(timezone.utc)
    if re.fullmatch(r"\d{2}:\d{2}", value) and date_hint:
        hour, minute = map(int, value.split(":"))
        local = datetime.strptime(date_hint, "%Y-%m-%d").replace(
            hour=hour, minute=minute, tzinfo=zone)
        return local.astimezone(timezone.utc)
    raise CapabilityError("invalid_time", "Unsupported time format")


def _parse_schedule_text(text: str, source: str, default_zone: str) -> list[dict]:
    stripped = text.strip()
    if not stripped:
        raise CapabilityError("empty_result", "Schedule text is empty")
    if stripped.startswith("["):
        try:
            raw = json.loads(stripped)
        except ValueError:
            raise CapabilityError("invalid_format", "Schedule JSON is invalid") from None
        if not isinstance(raw, list):
            raise CapabilityError("invalid_format", "Schedule JSON must be a list")
        items = []
        for entry in raw:
            if not isinstance(entry, dict):
                raise CapabilityError("invalid_format", "Schedule entry must be an object")
            zone = entry.get("timezone") or entry.get("tz") or default_zone
            start = entry.get("start")
            end = entry.get("end")
            label = entry.get("label") or entry.get("title") or ""
            if not isinstance(start, str) or not isinstance(end, str):
                raise CapabilityError("invalid_format", "Schedule entry needs start and end")
            items.append(_interval(start, end, zone, str(label), source))
        if not items:
            raise CapabilityError("empty_result", "No schedule entries found")
        return items
    items = []
    for line in stripped.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(
            r"^(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})\s*[-–]\s*(\d{2}:\d{2})\s+"
            r"(UTC|GMT|Etc/[A-Za-z_]+|[A-Za-z_]+/[A-Za-z0-9_+\-]+|[A-Z]{2,4})?\s*(.*)$", line)
        if match:
            date, start_clock, end_clock, zone, label = match.groups()
            zone = zone or default_zone
            start = f"{date}T{start_clock}:00"
            end = f"{date}T{end_clock}:00"
            items.append(_interval(start, end, zone, label.strip(), source))
            continue
        iso = re.match(r"^(\S+/\S+)\s*(.*)$", line)
        if iso and "T" in iso.group(1):
            start, end = iso.group(1).split("/", 1)
            items.append(_interval(start, end, default_zone, iso.group(2).strip(), source))
            continue
        raise CapabilityError("invalid_format", "Unrecognized schedule line")
    if not items:
        raise CapabilityError("empty_result", "No schedule entries found")
    return items


def _interval(start: str, end: str, zone_name: str, label: str, source: str) -> dict:
    zone = _zone(zone_name)
    date_hint = None
    start_utc = _parse_clock(start, date_hint, zone_name)
    date_hint = start[:10] if re.fullmatch(r"\d{4}-\d{2}-\d{2}T.*", start) else None
    if re.fullmatch(r"\d{2}:\d{2}", start) and re.fullmatch(r"\d{2}:\d{2}", end):
        raise CapabilityError("invalid_time", "Clock-only interval needs a date")
    end_utc = _parse_clock(end, start[:10], zone_name)
    if end_utc <= start_utc:
        raise CapabilityError("invalid_time", "Interval end must be after start")
    return {
        "label": label, "source": source, "zone": zone_name,
        "start_utc": start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end_utc": end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "start_local": start_utc.astimezone(zone).strftime("%Y-%m-%d %H:%M"),
        "end_local": end_utc.astimezone(zone).strftime("%Y-%m-%d %H:%M"),
        "_start": start_utc.timestamp(), "_end": end_utc.timestamp(),
    }


def _schedule_parse(ctx: Context, args: dict) -> dict:
    raw = args["text"]
    source = args.get("source")
    if isinstance(raw, dict):
        if "text" in raw:
            source = source or raw.get("source_ref")
            raw = raw["text"]
        elif "content" in raw:
            raw = raw["content"]
    if isinstance(raw, str) and raw.startswith("step:"):
        step_out, _ = _resolve_ref(raw, ctx.goal_inputs, ctx.step_outputs)
        if isinstance(step_out, dict) and "text" in step_out:
            raw = step_out["text"]
            source = source or step_out.get("source_ref")
    if not isinstance(raw, str):
        raise CapabilityError("invalid_input", "Schedule text must be a string")
    default_zone = args.get("default_zone", "UTC")
    items = _parse_schedule_text(raw, source or "inline", default_zone)
    return {"items": items, "count": len(items), "source_ref": source or "inline"}


def _time_normalize(ctx: Context, args: dict) -> dict:
    def _gather(value):
        if isinstance(value, str) and value.startswith("step:"):
            value, _ = _resolve_ref(value, ctx.goal_inputs, ctx.step_outputs)
        if isinstance(value, dict):
            value = value.get("items", [])
        return value if isinstance(value, list) else None

    raw_items = _gather(args.get("items")) if "items" in args else None
    if "inputs" in args:
        combined = []
        for entry in args["inputs"]:
            gathered = _gather(entry)
            if gathered is None:
                raise CapabilityError("invalid_input", "inputs entries must resolve to lists")
            combined.extend(gathered)
        raw_items = (raw_items or []) + combined
    if not isinstance(raw_items, list):
        raise CapabilityError("invalid_input", "items must be a list")
    zone_name = args.get("zone", "Asia/Shanghai")
    zone = _zone(zone_name)
    output = []
    for item in raw_items:
        if not isinstance(item, dict):
            raise CapabilityError("invalid_input", "Interval item must be an object")
        source_zone = item.get("zone") or zone_name
        start = item.get("start_utc") or item.get("start")
        end = item.get("end_utc") or item.get("end")
        if not isinstance(start, str) or not isinstance(end, str):
            raise CapabilityError("invalid_input", "Interval item needs start and end")
        start_dt = _parse_clock(start, None, source_zone)
        end_dt = _parse_clock(end, None, source_zone)
        if end_dt <= start_dt:
            raise CapabilityError("invalid_time", "Interval end must be after start")
        output.append({
            "label": item.get("label", ""), "source": item.get("source", ""),
            "zone": zone_name,
            "start_utc": start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_utc": end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "start_local": start_dt.astimezone(zone).strftime("%Y-%m-%d %H:%M"),
            "end_local": end_dt.astimezone(zone).strftime("%Y-%m-%d %H:%M"),
            "_start": start_dt.timestamp(), "_end": end_dt.timestamp(),
        })
    return {"items": output, "count": len(output), "zone": zone_name}


def _intersect(ctx: Context, args: dict) -> dict:
    def _gather(value):
        if isinstance(value, str) and value.startswith("step:"):
            value, _ = _resolve_ref(value, ctx.goal_inputs, ctx.step_outputs)
        if isinstance(value, dict):
            value = value.get("items", [])
        return value if isinstance(value, list) else None

    raw_items = None
    for key in ("items", "input"):
        if key in args:
            raw_items = _gather(args[key])
            break
    if "inputs" in args:
        combined = []
        for entry in args["inputs"]:
            gathered = _gather(entry)
            if gathered is None:
                raise CapabilityError("invalid_input", "inputs entries must resolve to lists")
            combined.extend(gathered)
        raw_items = (raw_items or []) + combined
    if not isinstance(raw_items, list):
        raise CapabilityError("invalid_input", "items must be a list")
    conflicts = []
    for i in range(len(raw_items)):
        for j in range(i + 1, len(raw_items)):
            left, right = raw_items[i], raw_items[j]
            if not isinstance(left, dict) or not isinstance(right, dict):
                raise CapabilityError("invalid_input", "Interval items must be objects")
            try:
                ls, le = float(left["_start"]), float(left["_end"])
                rs, re_ = float(right["_start"]), float(right["_end"])
            except (KeyError, TypeError, ValueError):
                raise CapabilityError("invalid_input", "Items must be normalized intervals") from None
            start, end = max(ls, rs), min(le, re_)
            if start < end:
                zone_name = left.get("zone") or right.get("zone") or "UTC"
                zone = _zone(zone_name)
                conflicts.append({
                    "start_utc": datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "end_utc": datetime.fromtimestamp(end, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "start_local": datetime.fromtimestamp(start, timezone.utc).astimezone(zone).strftime("%Y-%m-%d %H:%M"),
                    "end_local": datetime.fromtimestamp(end, timezone.utc).astimezone(zone).strftime("%Y-%m-%d %H:%M"),
                    "zone": zone_name,
                    "left": {"label": left.get("label", ""), "source": left.get("source", ""),
                             "start_local": left.get("start_local"), "end_local": left.get("end_local")},
                    "right": {"label": right.get("label", ""), "source": right.get("source", ""),
                              "start_local": right.get("start_local"), "end_local": right.get("end_local")},
                })
    return {"conflicts": conflicts, "count": len(conflicts)}


def _strip_internal(items):
    clean = []
    for item in items or []:
        if isinstance(item, dict):
            clean.append({k: v for k, v in item.items() if not k.startswith("_")})
    return clean


def _report_render(ctx: Context, args: dict) -> dict:
    items = args.get("items") or []
    conflicts = args.get("conflicts") or []
    for name, value in (("items", items), ("conflicts", conflicts)):
        if isinstance(value, str) and value.startswith("step:"):
            resolved, _ = _resolve_ref(value, ctx.goal_inputs, ctx.step_outputs)
            if isinstance(resolved, dict):
                resolved = resolved.get(name, resolved.get("items", resolved.get("conflicts", [])))
            if name == "items":
                items = resolved
            else:
                conflicts = resolved
        elif isinstance(value, dict):
            resolved = value.get(name, value.get("items", value.get("conflicts", [])))
            if name == "items":
                items = resolved
            else:
                conflicts = resolved
    title = args.get("title") or "任务报告"
    include_source = args.get("include_source", True)
    lines = [f"# {title}", ""]
    lines.append(f"- 生成时间：{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}")
    lines.append(f"- 冲突数：{len(conflicts)}")
    lines.append("")
    if conflicts:
        lines.append("## 冲突")
        for index, item in enumerate(conflicts, 1):
            if not isinstance(item, dict):
                continue
            lines.append(f"{index}. {item.get('start_local', '')} – {item.get('end_local', '')} "
                         f"（{item.get('zone', '')}；UTC {item.get('start_utc', '')} – {item.get('end_utc', '')}）")
            left, right = item.get("left") or {}, item.get("right") or {}
            lines.append(f"   - {left.get('label', '')}：{left.get('start_local', '')} – {left.get('end_local', '')}"
                         + (f" ｜ 来源：{left.get('source')}" if include_source and left.get("source") else ""))
            lines.append(f"   - {right.get('label', '')}：{right.get('start_local', '')} – {right.get('end_local', '')}"
                         + (f" ｜ 来源：{right.get('source')}" if include_source and right.get("source") else ""))
        lines.append("")
    if items:
        lines.append("## 条目")
        for index, item in enumerate(_strip_internal(items), 1):
            if not isinstance(item, dict):
                continue
            lines.append(f"{index}. {item.get('label', '')} ｜ {item.get('start_local', item.get('start_utc', ''))} – "
                         f"{item.get('end_local', item.get('end_utc', ''))}"
                         + (f" ｜ 来源：{item.get('source')}" if include_source and item.get("source") else ""))
        lines.append("")
    content = "\n".join(lines).rstrip() + "\n"
    ctx.run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = ctx.run_dir / "report.md"
    if path.is_symlink():
        raise CapabilityError("path_not_allowed", "Output path is a symlink")
    data = content.encode("utf-8")
    path.write_bytes(data)
    return {"path": str(path), "sha256": _sha(data), "content": content,
            "conflict_count": len(conflicts), "item_count": len(items)}


def _data_diff(ctx: Context, args: dict) -> dict:
    current, previous = args["current"], args["previous"]
    for name in ("current", "previous"):
        value = args[name]
        if isinstance(value, str) and value.startswith("step:"):
            resolved, _ = _resolve_ref(value, ctx.goal_inputs, ctx.step_outputs)
        elif isinstance(value, dict):
            resolved = value
        else:
            resolved = None
        if resolved is not None:
            resolved = resolved.get("items", resolved.get(name, []))
            if name == "current":
                current = resolved
            else:
                previous = resolved
    if not isinstance(current, list) or not isinstance(previous, list):
        raise CapabilityError("invalid_input", "diff inputs must be lists")
    key = args.get("key", "id")
    if not isinstance(key, str) or not key:
        raise CapabilityError("invalid_input", "key must be a nonempty string")

    def index(items):
        result = {}
        for item in items:
            if not isinstance(item, dict) or key not in item:
                raise CapabilityError("invalid_input", "Every diff item needs the key field")
            result[str(item[key])] = item
        return result

    cur, prev = index(current), index(previous)
    added = [cur[k] for k in cur if k not in prev]
    removed = [prev[k] for k in prev if k not in cur]
    changed = []
    unchanged = []
    for key_value in cur:
        if key_value in prev:
            if json.dumps(cur[key_value], sort_keys=True, ensure_ascii=False) != json.dumps(
                    prev[key_value], sort_keys=True, ensure_ascii=False):
                changed.append({"key": key_value, "before": prev[key_value], "after": cur[key_value]})
            else:
                unchanged.append(cur[key_value])
    return {"added": added, "removed": removed, "changed": changed, "unchanged": unchanged,
            "counts": {"added": len(added), "removed": len(removed),
                       "changed": len(changed), "unchanged": len(unchanged)},
            "changed_any": bool(added or removed or changed)}


def _canonical_url(raw: str) -> str:
    parts = urlsplit(raw.strip())
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith(("utm_", "fbclid", "gclid", "spm", "ref_"))]
    path = parts.path or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path,
                       urlencode(query), ""))


def _alias_url(raw):
    if not isinstance(raw, str):
        return None
    try:
        p = urlsplit(raw)
        if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
            return None
        origin = (p.scheme, p.hostname, p.port or (443 if p.scheme == "https" else 80))
        if re.search(r"(?i)(?:^|[/_-])(login|signin|auth|oauth|sso|logout)(?:$|[/_-])", p.path):
            return None
        return _canonical_url(raw), origin
    except ValueError:
        return None


def _observed_aliases(ctx, refs):
    if not isinstance(refs, list):
        raise CapabilityError("invalid_input", "alias_evidence must be a list of web.fetch step refs")
    proofs = []
    for ref in refs:
        if not isinstance(ref, str) or not ref.startswith("step:"):
            raise CapabilityError("invalid_input", "Alias evidence must reference web.fetch steps")
        sid = ref[5:]
        obs = ctx.step_outputs.get(sid)
        if ctx.step_capabilities.get(sid) != "web.fetch@1" or not _http_observation(obs):
            continue
        if not 200 <= obs["status"] < 300 or obs["status"] == 206 or obs.get("truncated") or obs.get("login_wall"):
            continue
        chain = obs.get("redirects")
        if not isinstance(chain, list) or not chain:
            continue
        final = _alias_url(obs["url"])
        paths = []
        for hop in chain:
            if not isinstance(hop, dict) or hop.get("status") not in (301, 308):
                break
            src, dst = _alias_url(hop.get("from")), _alias_url(hop.get("to"))
            if not src or not dst or src[1] != dst[1] or (paths and paths[-1] != src[0]):
                break
            if not paths:
                paths.append(src[0])
            if dst[0] in paths:
                break
            paths.append(dst[0])
        else:
            if final and paths[-1] == final[0]:
                for src in paths[:-1]:
                    proofs.append({"step_id":sid,"source_ref":ref,"from":src,"to":final[0],"sha256":obs["sha256"]})
    destinations = {}
    for proof in proofs:
        destinations.setdefault(proof["from"], set()).add(proof["to"])
    # Conservative: contradictory observations or overlapping unresolved chains
    # are kept separate rather than inferred to be the same channel.
    accepted = [p for p in proofs if len(destinations[p["from"]]) == 1
                and p["to"] not in destinations]
    return {p["from"]:p["to"] for p in accepted}, accepted


def _data_dedupe(ctx: Context, args: dict) -> dict:
    items = args["items"]
    if isinstance(items, str) and items.startswith("step:"):
        items, _ = _resolve_ref(items, ctx.goal_inputs, ctx.step_outputs)
    if isinstance(items, dict):
        items = items.get("items", [])
    if not isinstance(items, list):
        raise CapabilityError("invalid_input", "items must be a list")
    key_fields = args.get("key_fields")
    if key_fields is not None and (not isinstance(key_fields, list) or not key_fields
                                   or any(not isinstance(f, str) or not f for f in key_fields)):
        raise CapabilityError("invalid_input", "key_fields must be a nonempty list of field names")
    aliases, proofs = _observed_aliases(ctx, args.get("alias_evidence", []))
    seen = {}
    order = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise CapabilityError("invalid_input", "dedupe items must be objects")
        url = item.get("url")
        identity = _alias_url(url)
        if key_fields:
            if any(f not in item or item[f] is None or item[f] == "" for f in key_fields):
                key = ("unidentified", index)
            else:
                key = "fields:" + json.dumps({f: item[f] for f in key_fields},
                                             sort_keys=True, ensure_ascii=False)
        else:
            key = aliases.get(identity[0], identity[0]) if identity else ("unidentified", index)
        if key in seen:
            existing = seen[key]
            sources = existing.setdefault("sources", [])
            if item.get("source") and item["source"] not in sources:
                sources.append(item["source"])
            if item.get("url") and item["url"] not in existing.setdefault("original_urls", []):
                existing["original_urls"].append(item["url"])
            if key_fields:
                dates = existing.setdefault("dates", [])
                if existing.get("date") is not None and existing["date"] not in dates:
                    dates.append(existing["date"])
                if item.get("date") is not None and item["date"] not in dates:
                    dates.append(item["date"])
                if len(dates) > 1:
                    existing["date_uncertain"] = True
                if existing.get("date") is None and item.get("date") is not None:
                    existing["date"] = item["date"]
            continue
        copy = dict(item)
        if key_fields:
            if item.get("source"):
                copy["sources"] = [item["source"]]
            if isinstance(url, str) and url:
                copy["original_urls"] = [url]
            if item.get("date") is not None:
                copy["dates"] = [item["date"]]
        else:
            copy["canonical_url"] = key if isinstance(key, str) and key.startswith("http") else None
            copy["sources"] = [item["source"]] if item.get("source") else []
            copy["original_urls"] = [url] if isinstance(url, str) else []
        seen[key] = copy
        order.append(key)
    output = [seen[k] for k in order]
    return {"items": output, "count": len(output), "original_count": len(items), "alias_evidence": proofs if not key_fields else []}


def _http_observation(value: dict) -> bool:
    """Recognize a web.fetch result, not arbitrary user JSON containing status."""
    return (isinstance(value, dict) and type(value.get("status")) is int
            and isinstance(value.get("url"), str)
            and isinstance(value.get("content_type"), str)
            and isinstance(value.get("sha256"), str)
            and isinstance(value.get("text"), str))


def _json_parse(ctx: Context, args: dict) -> dict:
    raw = args["text"]
    if isinstance(raw, str) and raw.startswith("step:"):
        raw, _ = _resolve_ref(raw, ctx.goal_inputs, ctx.step_outputs)
    if isinstance(raw, dict):
        # HTTP status is legitimate evidence for health probes, but not proof
        # that the response body is a complete data collection.
        if _http_observation(raw):
            if not 200 <= raw["status"] < 300 or raw["status"] == 206:
                raise CapabilityError("http_status", "HTTP response is not a complete successful collection")
            if raw.get("truncated"):
                raise CapabilityError("incomplete_data", "HTTP response was truncated")
        if "text" in raw:
            raw = raw["text"]
        elif "content" in raw:
            raw = raw["content"]
    if not isinstance(raw, str):
        raise CapabilityError("invalid_input", "JSON text must be a string")
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise CapabilityError("invalid_format", "Invalid JSON text") from None
    field = args.get("field")
    if field:
        if not isinstance(parsed, dict) or field not in parsed:
            raise CapabilityError("invalid_format", "Requested field is missing")
        parsed = parsed[field]
    elif isinstance(parsed, dict) and "items" in parsed:
        parsed = parsed["items"]
    if not isinstance(parsed, list):
        raise CapabilityError("invalid_format", "JSON value must be a list")
    return {"items": parsed, "count": len(parsed)}


def _model_analyze(ctx: Context, args: dict) -> dict:
    if ctx.model_call is None:
        raise CapabilityError("no_model_route", "No qualified model route is configured")
    prompt = args["prompt"]
    payload = args.get("input")
    if isinstance(payload, str) and payload.startswith("step:"):
        payload, _ = _resolve_ref(payload, ctx.goal_inputs, ctx.step_outputs)
    elif isinstance(payload, list):
        resolved = []
        for entry in payload:
            if isinstance(entry, str) and entry.startswith("step:"):
                value, _ = _resolve_ref(entry, ctx.goal_inputs, ctx.step_outputs)
                resolved.append(value)
            else:
                resolved.append(entry)
        payload = resolved
    result = ctx.model_call(prompt, payload)
    if not isinstance(result, dict) or not isinstance(result.get("text"), str) or not result["text"].strip():
        raise CapabilityError("model_failed", "Model returned no usable text")
    return result


HANDLERS = {
    "file.read@1": _file_read,
    "schedule.parse@1": _schedule_parse,
    "time.normalize@1": _time_normalize,
    "interval.intersect@1": _intersect,
    "report.render@1": _report_render,
    "data.diff@1": _data_diff,
    "data.dedupe@1": _data_dedupe,
    "json.parse@1": _json_parse,
    "model.analyze@1": _model_analyze,
}


def _register_publish() -> None:
    from . import publish as _publish
    HANDLERS.update({
        "publish.time@1": _publish._publish_time,
        "publish.media@1": _publish._publish_media,
        "publish.package@1": _publish._publish_package,
        "publish.preflight@1": _publish._publish_preflight,
        "publish.reconcile@1": _publish._publish_reconcile,
    })


def _web_fetch(ctx: Context, args: dict) -> dict:
    from . import web_fetch
    return web_fetch.fetch(ctx, args)


def _web_browse(ctx: Context, args: dict) -> dict:
    from . import browser_page
    return browser_page.browse(ctx, args)


HANDLERS["web.fetch@1"] = _web_fetch
HANDLERS["web.browse@1"] = _web_browse


def _dataops_handler(name: str):
    def handler(ctx: Context, args: dict) -> dict:
        from . import dataops
        return getattr(dataops, name)(ctx, args)
    return handler


for _cap_id, _fn in {
    "list.merge@1": "list_merge", "list.filter@1": "list_filter", "list.sort@1": "list_sort",
    "list.limit@1": "list_limit", "number.threshold@1": "number_threshold",
    "content.check@1": "content_check", "links.screen@1": "links_screen",
    "state.models@1": "state_models", "rules.reconcile@1": "rules_reconcile",
}.items():
    HANDLERS[_cap_id] = _dataops_handler(_fn)
_register_publish()


def execute_step(ctx: Context, step: dict) -> dict:
    cap_id, cap = validate_step_shape(step)
    if cap.cost == "model" and ctx.model_call is None:
        raise CapabilityError("no_model_route", "No qualified model route is configured")
    args = {key: value for key, value in step.items() if key not in ("id", "cap")}
    handler = HANDLERS[cap_id]
    output = handler(ctx, args)
    if not isinstance(output, dict):
        raise CapabilityError("invalid_output", "Capability returned an invalid result")
    return output


def evaluate_checks(checks: list[str], goal_inputs: dict, step_outputs: dict,
                    evidence: list[dict], final: dict) -> list[str]:
    """Return a list of unmet check names; empty means the checks passed."""
    failed = []
    for check in checks:
        if check == "both_inputs_covered":
            covered = {item.get("source_ref") for item in evidence if item.get("source_ref")}
            if not all(name in covered for name in goal_inputs):
                failed.append(check)
        elif check == "source_reference_per_item":
            items = []
            if isinstance(final, dict):
                items = final.get("conflicts") or final.get("items") or []
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        failed.append(check)
                        break
                    if "left" in item or "right" in item:
                        if not ((item.get("left") or {}).get("source")
                                and (item.get("right") or {}).get("source")):
                            failed.append(check)
                            break
                    elif not item.get("source") and not item.get("sources"):
                        failed.append(check)
                        break
        elif check == "nonempty_result":
            if isinstance(final, dict):
                count = final.get("count", final.get("conflict_count"))
                if count == 0 or (count is None and not any(final.values())):
                    failed.append(check)
            elif not final:
                failed.append(check)
        else:
            failed.append(check)
    return failed
