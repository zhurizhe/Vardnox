"""Deterministic list, threshold, content, link and runtime-state capabilities."""

from datetime import datetime, timezone
import json
import re
from urllib.parse import urlsplit

from .capabilities import CapabilityError, _resolve_ref

_WRITE_WORDS = (
    "login", "logout", "signin", "signout", "signup", "register", "delete", "remove",
    "upload", "edit", "update", "submit", "publish", "post", "pay", "checkout", "send",
    "message", "contact", "apply", "admin", "settings", "password", "reset", "withdraw",
    "purchase",
)
_WRITE_RE = re.compile(r"(?<![a-z])(" + "|".join(_WRITE_WORDS) + r")(?![a-z])", re.I)
_OPERATORS = {
    "le": lambda a, b: a <= b,
    "lt": lambda a, b: a < b,
    "ge": lambda a, b: a >= b,
    "gt": lambda a, b: a > b,
    "eq": lambda a, b: a == b,
    "ne": lambda a, b: a != b,
}


def _resolve_list(ctx, value, name="items"):
    if isinstance(value, str) and value.startswith(("step:", "ref:")):
        resolved, _ = _resolve_ref(value, ctx.goal_inputs, ctx.step_outputs)
    else:
        resolved = value
    if isinstance(resolved, dict):
        resolved = resolved.get("items", resolved.get("links", []))
    if not isinstance(resolved, list):
        raise CapabilityError("invalid_input", f"{name} must be a list")
    return resolved


def _field(item, name: str):
    current = item
    for part in name.split("."):
        if not isinstance(current, dict) or part not in current:
            return False, None
        current = current[part]
    return True, current


def list_merge(ctx, args: dict) -> dict:
    merged = []
    counts = []
    for index, entry in enumerate(args["inputs"]):
        items = _resolve_list(ctx, entry, f"inputs[{index}]")
        counts.append(len(items))
        merged.extend(items)
    return {"items": merged, "count": len(merged), "input_counts": counts}


def list_filter(ctx, args: dict) -> dict:
    items = _resolve_list(ctx, args["items"])
    field = args["field"]
    if not isinstance(field, str) or not field.strip():
        raise CapabilityError("invalid_input", "field must be a nonempty string")
    checks = 0
    for key in ("equals", "not_equals", "exists", "not_exists", "in", "not_in", "contains"):
        if key in args:
            checks += 1
            if key in ("exists", "not_exists") and type(args[key]) is not bool:
                raise CapabilityError("invalid_input", f"{key} must be true or false")
            if key in ("in", "not_in") and not isinstance(args[key], list):
                raise CapabilityError("invalid_input", f"{key} must be a list")
            if key == "contains" and not isinstance(args[key], str):
                raise CapabilityError("invalid_input", "contains must be a string")
    if checks == 0:
        raise CapabilityError("invalid_input", "At least one filter condition is required")
    kept = []
    for item in items:
        if not isinstance(item, dict):
            raise CapabilityError("invalid_input", "filter items must be objects")
        present, value = _field(item, field)
        ok = True
        if "exists" in args:
            ok = ok and ((present and value is not None) is args["exists"])
        if "not_exists" in args:
            ok = ok and ((not present or value is None) is args["not_exists"])
        if "equals" in args:
            ok = ok and present and value == args["equals"]
        if "not_equals" in args:
            ok = ok and (not present or value != args["not_equals"])
        if "in" in args:
            ok = ok and present and value in args["in"]
        if "not_in" in args:
            ok = ok and (not present or value not in args["not_in"])
        if "contains" in args:
            ok = ok and present and isinstance(value, str) and args["contains"] in value
        if ok:
            kept.append(item)
    return {"items": kept, "count": len(kept), "total": len(items)}


def list_sort(ctx, args: dict) -> dict:
    items = _resolve_list(ctx, args["items"])
    field = args["field"]
    order = args.get("order", "asc")
    if order not in ("asc", "desc"):
        raise CapabilityError("invalid_input", "order must be asc or desc")
    present, absent = [], []
    for item in items:
        if not isinstance(item, dict):
            raise CapabilityError("invalid_input", "sort items must be objects")
        found, value = _field(item, field)
        if not found or value is None:
            absent.append(item)
        else:
            present.append((value, item))

    def sort_key(pair):
        value = pair[0]
        return (type(value).__name__, value) if isinstance(value, (int, float, str)) else (
            "other", json.dumps(value, sort_keys=True, ensure_ascii=False))

    try:
        present.sort(key=sort_key, reverse=(order == "desc"))
    except TypeError:
        raise CapabilityError("invalid_input", "Field values cannot be sorted together") from None
    output = [item for _, item in present] + absent
    return {"items": output, "count": len(output), "order": order, "field": field}


def list_limit(ctx, args: dict) -> dict:
    items = _resolve_list(ctx, args["items"])
    count = args["count"]
    source = args.get("from", "first")
    if type(count) is not int or not 0 <= count <= 10000:
        raise CapabilityError("invalid_input", "count must be an integer from 0 to 10000")
    if source not in ("first", "last"):
        raise CapabilityError("invalid_input", "from must be first or last")
    selected = items[:count] if source == "first" else (items[-count:] if count else [])
    return {"items": selected, "count": len(selected), "total": len(items)}


def number_threshold(ctx, args: dict) -> dict:
    items = _resolve_list(ctx, args["items"])
    value_field = args.get("value_field", "value")
    operator = args.get("operator", "le")
    if operator not in _OPERATORS:
        raise CapabilityError("invalid_input", "operator must be le, lt, ge, gt, eq or ne")
    if "threshold" not in args and "threshold_field" not in args:
        raise CapabilityError("invalid_input", "threshold or threshold_field is required")
    fixed = args.get("threshold")
    if fixed is not None and (type(fixed) not in (int, float)):
        raise CapabilityError("invalid_input", "threshold must be a number")
    threshold_field = args.get("threshold_field")
    baseline_field = args.get("baseline_field")
    results = []
    alerts = unknowns = 0
    for item in items:
        if not isinstance(item, dict):
            raise CapabilityError("invalid_input", "threshold items must be objects")
        _, value = _field(item, value_field)
        if threshold_field is not None:
            _, threshold = _field(item, threshold_field)
        else:
            threshold = fixed
        entry = {"item_key": item.get("key", item.get("id")), "value": value,
                 "threshold": threshold, "alert": None, "reason": None}
        if value is None or type(value) not in (int, float):
            entry["reason"] = "missing_value" if value is None else "not_numeric"
        elif type(threshold) not in (int, float):
            entry["reason"] = "threshold_missing" if threshold is None else "threshold_not_numeric"
        else:
            entry["alert"] = bool(_OPERATORS[operator](value, threshold))
            alerts += 1 if entry["alert"] else 0
        if entry["alert"] is None:
            unknowns += 1
        if baseline_field is not None:
            found, baseline = _field(item, baseline_field)
            if found and type(baseline) in (int, float):
                entry["diff"] = round(value - baseline, 6) if type(value) in (int, float) else None
            else:
                entry["diff"] = None
                entry["baseline_reason"] = "baseline_missing"
        results.append(entry)
    return {"items": results, "count": len(results), "alerts": alerts, "unknowns": unknowns,
            "operator": operator, "threshold": fixed if threshold_field is None else None}


def content_check(ctx, args: dict) -> dict:
    text = args["text"]
    if isinstance(text, str) and text.startswith(("step:", "ref:")):
        resolved, _ = _resolve_ref(text, ctx.goal_inputs, ctx.step_outputs)
        if isinstance(resolved, dict):
            resolved = resolved.get("text", "")
        text = resolved if isinstance(resolved, str) else ""
    if not isinstance(text, str):
        raise CapabilityError("invalid_input", "text must be a string")
    must = args.get("must_contain", [])
    must_not = args.get("must_not_contain", [])
    for name, value in (("must_contain", must), ("must_not_contain", must_not)):
        if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
            raise CapabilityError("invalid_input", f"{name} must be a list of nonempty strings")
    if not must and not must_not:
        raise CapabilityError("invalid_input", "must_contain or must_not_contain is required")
    missing = [item for item in must if item not in text]
    forbidden = [item for item in must_not if item in text]
    return {"passed": not missing and not forbidden, "missing": missing,
            "forbidden_found": forbidden,
            "checked": {"must_contain": len(must), "must_not_contain": len(must_not)}}


def links_screen(ctx, args: dict) -> dict:
    links = _resolve_list(ctx, args["links"], "links")
    base = args.get("base_url")
    base_host = urlsplit(base).hostname if isinstance(base, str) and base else None
    items = []
    external_count = write_count = 0
    for entry in links:
        if isinstance(entry, str):
            url, label = entry, ""
        elif isinstance(entry, dict):
            url, label = entry.get("url") or "", entry.get("text") or ""
        else:
            continue
        if not url:
            continue
        host = urlsplit(url).hostname
        external = bool(base_host and host and host.lower() != base_host.lower())
        probe = url + " " + label
        matched = sorted(set(match.group(1).lower() for match in _WRITE_RE.finditer(probe)))
        write_like = bool(matched)
        external_count += 1 if external else 0
        write_count += 1 if write_like else 0
        items.append({"url": url, "text": label[:120], "external": external,
                      "write_like": write_like, "matched": matched})
    return {"items": items, "count": len(items), "external_count": external_count,
            "write_like_count": write_count}


def state_models(ctx, args: dict) -> dict:
    state = getattr(ctx, "state", None)
    config = getattr(ctx, "config", None)
    if state is None or not isinstance(config, dict):
        raise CapabilityError("state_unavailable", "Runtime state is not available for this step")
    from .models import ModelConfigError, load_models_config
    try:
        catalog = load_models_config(config)
    except ModelConfigError:
        raise CapabilityError("model_config", "Model configuration is invalid") from None
    candidates = []
    if not catalog.legacy:
        for candidate in catalog.candidates:
            candidates.append({
                "alias": candidate.alias, "provider": candidate.provider, "model": candidate.model,
                "enabled": candidate.enabled, "permission": candidate.permission,
                "pricing": candidate.pricing, "data_classes": list(candidate.data_classes),
                "credential_present": candidate.credential_present,
                "limit_pool": candidate.limit_pool, "fee_info": candidate.fee_info,
                "position": candidate.position,
            })
    cooldowns = []
    for row in state.db.execute(
            "SELECT pool_key,until,reason,updated FROM model_cooldowns ORDER BY pool_key"):
        cooldowns.append(dict(row))
    last_attempts = {}
    for row in state.db.execute(
            "SELECT candidate_alias AS alias,model,status,error_code,created,updated "
            "FROM transport_requests ORDER BY id DESC LIMIT 100"):
        entry = dict(row)
        entry["source"] = "transport"
        entry["outcome"] = entry.pop("status") or "unknown"
        entry["charged_at"] = entry.pop("created")
        entry["finished_at"] = entry.pop("updated")
        last_attempts.setdefault(entry["alias"], entry)
    for row in state.db.execute(
            "SELECT alias,model,outcome,error_code,charged_at,finished_at FROM call_attempts "
            "WHERE alias IS NOT NULL ORDER BY id DESC LIMIT 100"):
        entry = dict(row)
        entry["source"] = "harness"
        existing = last_attempts.get(entry["alias"])
        if existing is None or (entry.get("finished_at") or 0) > (existing.get("finished_at") or 0):
            last_attempts[entry["alias"]] = entry
    return {"observed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "legacy": catalog.legacy, "candidates": candidates, "cooldowns": cooldowns,
            "last_attempts": last_attempts}


def rules_reconcile(ctx, args: dict) -> dict:
    """Evidence matching is not a determination of legality or permission."""
    from datetime import date
    ref = args["evidence"]
    if not isinstance(ref, str) or not ref.startswith("ref:"):
        raise CapabilityError("invalid_input", "Rule evidence must be a separate original goal input")
    evidence = _resolve_list(ctx, ref, "evidence")
    claims = _resolve_list(ctx, args["items"])
    source_index = {}
    for entry in evidence:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not entry["id"]:
            raise CapabilityError("invalid_input", "Evidence needs a stable id")
        if entry["id"] in source_index:
            raise CapabilityError("invalid_input", "Duplicate rule evidence id")
        source_index[entry["id"]] = entry
    seen = set()
    results = []
    for claim in claims:
        if not isinstance(claim, dict) or not isinstance(claim.get("id"), str) or not claim["id"]:
            raise CapabilityError("invalid_input", "Claim needs a stable id")
        key = claim["id"]
        if key in seen:
            raise CapabilityError("invalid_input", "Duplicate rule claim id")
        seen.add(key)
        ev = source_index.get(key, {})
        body, source, day, authority = (ev.get(k) for k in ("text","source","date","authority"))
        scope, quote, condition, decision = (claim.get(k) for k in ("scope","quote","condition","decision"))
        try:
            u = urlsplit(source if isinstance(source, str) else "")
            valid_source = u.scheme in ("http","https") and bool(u.hostname) and not u.username and not u.password
            valid_date = isinstance(day, str) and date.fromisoformat(day).isoformat() == day
        except (ValueError, TypeError):
            valid_source = valid_date = False
        def excerpt(v):
            return isinstance(v, str) and bool(v.strip()) and isinstance(body, str) and v in body
        valid_decision = isinstance(decision, str) and decision in ("conditional", "allowed", "prohibited")
        matched = (
            authority == "official" and valid_source and valid_date and valid_decision
            and excerpt(scope) and excerpt(quote)
            and (excerpt(condition) if decision == "conditional" or condition is not None else True)
        )
        results.append({"id":key, "source":source, "date":day, "authority":authority,
                        "decision":decision if valid_decision else "unknown",
                        "scope":scope, "quote":quote, "condition":condition,
                        "status":"evidence_matched" if matched else "unverified"})
    conflicts = []
    for i, a in enumerate(results):
        if a["status"] != "evidence_matched":
            continue
        for b in results[i+1:]:
            if b["status"] != "evidence_matched":
                continue
            if " ".join(a["scope"].casefold().split()) != " ".join(b["scope"].casefold().split()):
                continue
            decisions = {a["decision"], b["decision"]}
            if "prohibited" in decisions and decisions & {"allowed", "conditional"}:
                conflicts.append({"ids":[a["id"],b["id"]],"scope":a["scope"]})
    return {"items":results,"count":len(results),"possible_conflicts":conflicts,
            "missing_claims":[key for key in source_index if key not in seen],
            "review_required":True,"publication_authorized":False}
