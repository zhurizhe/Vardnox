"""Read-only publishing assistance (P3).

These capabilities prepare a local manuscript package, validate schedule
times and media, run a versioned preflight bound to a content/rules snapshot
and reconcile planned items against read-only remote records.

They never upload, create remote drafts, schedule or publish: there is no
write capability in the catalog and the optional remote query is restricted
to approved origins with GET only, no redirects and no credentials.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
import re
import stat
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import capabilities
from .capabilities import CapabilityError, _resolve_ref, _sha


# ---------------------------------------------------------------------------
# Safe file access


def _resolve_inside(ctx, raw):
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw or "\n" in raw:
        raise CapabilityError("invalid_path", "Path must be a nonempty single-line string")
    roots = [Path(root).resolve() for root in ctx.allowed_roots]
    if not roots:
        raise CapabilityError("path_not_allowed", "No approved root configured")
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = roots[0] / candidate
    try:
        resolved = candidate.resolve(strict=False)
    except OSError:
        raise CapabilityError("invalid_path", "Path cannot be resolved") from None
    containing = None
    for root in roots:
        if resolved == root or root in resolved.parents:
            containing = root
            break
    if containing is None:
        raise CapabilityError("path_not_allowed", "Path is outside approved roots")
    current = containing
    for part in resolved.relative_to(containing).parts:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            raise CapabilityError("file_unavailable", "File is missing", retryable=True) from None
        except PermissionError:
            raise CapabilityError("permission_denied", "File is not readable") from None
        except OSError:
            raise CapabilityError("file_unavailable", "File cannot be inspected",
                                  retryable=True) from None
        if stat.S_ISLNK(info.st_mode):
            raise CapabilityError("path_not_allowed", "Symbolic links are not allowed")
    return resolved


def _read_regular(ctx, raw, *, limit=None):
    """Read the actual bytes of one regular file inside an approved root."""
    path = _resolve_inside(ctx, raw)
    allowed = ctx.max_bytes if limit is None else min(ctx.max_bytes, limit)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise CapabilityError("file_unavailable", "File is missing", retryable=True) from None
    except PermissionError:
        raise CapabilityError("permission_denied", "File is not readable") from None
    except OSError:
        raise CapabilityError("file_unavailable", "File cannot be opened",
                              retryable=True) from None
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise CapabilityError("unsupported_format", "Only regular files are supported")
        if before.st_size > allowed:
            raise CapabilityError("budget_exhausted", "File exceeds byte budget")
        chunks = []
        remaining = allowed + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) > allowed:
            raise CapabilityError("budget_exhausted", "File exceeds byte budget")
        after = os.fstat(fd)
    finally:
        os.close(fd)
    if (before.st_ino, before.st_dev, before.st_size, before.st_mtime_ns) != (
            after.st_ino, after.st_dev, after.st_size, after.st_mtime_ns):
        raise CapabilityError("file_changed", "File changed during verification")
    try:
        current = os.lstat(path)
    except OSError:
        raise CapabilityError("file_changed", "File was replaced during verification") from None
    if stat.S_ISLNK(current.st_mode) or (current.st_ino, current.st_dev) != (
            before.st_ino, before.st_dev):
        raise CapabilityError("file_changed", "File was replaced during verification")
    if len(data) != before.st_size:
        raise CapabilityError("file_changed", "File size changed during verification")
    ctx.charge_bytes(len(data))
    return path.name, data, _sha(data)


def _resolve_path_arg(ctx, value):
    if isinstance(value, str) and value.startswith("ref:"):
        value, _ = _resolve_ref(value, ctx.goal_inputs, ctx.step_outputs)
    if not isinstance(value, str):
        raise CapabilityError("invalid_input", "Path reference must resolve to a string")
    return value


# ---------------------------------------------------------------------------
# Schedule time validation


def _format_offset(delta) -> str:
    total = int(delta.total_seconds())
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"{sign}{total // 3600:02d}:{(total % 3600) // 60:02d}"


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now_epoch(ctx, override=None) -> float:
    if override is not None:
        if isinstance(override, (int, float)):
            return float(override)
        parsed = _parse_iso_instant(override)
        return parsed.timestamp()
    fixed = getattr(ctx, "now", None)
    return float(fixed) if fixed is not None else time.time()


def _parse_iso_instant(value: str) -> datetime:
    text = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}(:\d{2})?", text):
        text = text.replace(" ", "T") + "Z"
    elif re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?", text):
        text = text + "Z"
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise CapabilityError("invalid_time", "Unrecognized timestamp") from None
    if parsed.tzinfo is None:
        raise CapabilityError("timezone_required", "Timestamp needs an explicit offset")
    return parsed


def validate_schedule_time(local_text: str, tz_name: str | None, *,
                           now: float | None = None) -> dict:
    """Validate one scheduled local time without silently moving it."""
    if not isinstance(local_text, str) or not local_text.strip():
        raise CapabilityError("invalid_time", "Scheduled time must be a nonempty string")
    text = local_text.strip()
    zone = None
    if tz_name is not None and isinstance(tz_name, str) and tz_name.strip():
        try:
            zone = ZoneInfo(tz_name.strip())
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            raise CapabilityError("invalid_timezone", "Unknown timezone") from None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?(Z|[+-]\d{2}:\d{2})", text):
        aware = _parse_iso_instant(text)
        shown = aware.astimezone(zone) if zone is not None else aware
        local_label = shown.strftime("%Y-%m-%d %H:%M")
        zone_label = tz_name.strip() if zone is not None else (
            "UTC" + _format_offset(aware.utcoffset()))
        explicit_offset = _format_offset(aware.utcoffset())
    elif re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?", text):
        if zone is None:
            raise CapabilityError("timezone_required", "Local time requires a timezone")
        naive = datetime.fromisoformat(text.replace(" ", "T"))
        first = naive.replace(tzinfo=zone, fold=0)
        second = naive.replace(tzinfo=zone, fold=1)
        roundtrip = first.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None)
        if roundtrip != naive:
            raise CapabilityError("time_nonexistent",
                                  "Local time does not exist in this timezone")
        if first.utcoffset() != second.utcoffset():
            raise CapabilityError("time_ambiguous",
                                  "Local time is ambiguous; provide an explicit offset")
        aware = first
        explicit_offset = _format_offset(first.utcoffset())
        local_label = naive.strftime("%Y-%m-%d %H:%M")
        zone_label = tz_name.strip()
    else:
        raise CapabilityError("invalid_time", "Unsupported scheduled time format")
    utc_dt = aware.astimezone(timezone.utc)
    epoch = int(utc_dt.timestamp())
    warnings = []
    in_past = now is not None and epoch < now
    if in_past:
        warnings.append("scheduled_in_past")
    local_date = local_label.split(" ")[0]
    utc_date = utc_dt.strftime("%Y-%m-%d")
    return {
        "local": local_label, "timezone": zone_label, "offset": explicit_offset,
        "utc": _iso_utc(utc_dt), "epoch": epoch,
        "cross_day": local_date != utc_date, "in_past": in_past,
        "warnings": warnings,
    }


def _publish_time(ctx, args: dict) -> dict:
    now = _now_epoch(ctx, args.get("now"))
    return validate_schedule_time(args["local"], args.get("timezone"), now=now)


# ---------------------------------------------------------------------------
# Media validation

_EXT_MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp",
}


def _detect_mime(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _verify_media_file(ctx, raw: str, rules: dict | None = None) -> dict:
    name, data, digest = _read_regular(ctx, raw)
    suffix = Path(name).suffix.lower()
    expected = _EXT_MIME.get(suffix)
    if expected is None:
        raise CapabilityError("unsupported_format", "Unsupported media file type")
    detected = _detect_mime(data)
    if detected is None or detected != expected:
        raise CapabilityError("type_mismatch", "Media content does not match its file type")
    if rules is not None:
        allowed = rules.get("allowed_media_types")
        if isinstance(allowed, list) and allowed and detected not in allowed:
            raise CapabilityError("media_type_not_allowed", "Media type is not allowed by rules")
        max_media_bytes = rules.get("max_media_bytes")
        if isinstance(max_media_bytes, int) and len(data) > max_media_bytes:
            raise CapabilityError("limit_exceeded", "Media file exceeds platform size limit")
    return {"name": name, "mime": detected, "bytes": len(data), "sha256": digest}


def _load_rules(ctx, value, platform: str | None = None, version: str | None = None) -> dict:
    """Load a platform rules snapshot from an approved file or step output."""
    if value is None:
        return {"known": False, "reason": "rules_unknown", "rules": None,
                "digest": None, "version": version, "platform": platform}
    if isinstance(value, str):
        if value.startswith("step:"):
            value, _ = _resolve_ref(value, ctx.goal_inputs, ctx.step_outputs)
        elif value.startswith("ref:"):
            value, _ = _resolve_ref(value, ctx.goal_inputs, ctx.step_outputs)
        if isinstance(value, str):
            name, data, digest = _read_regular(ctx, value)
            try:
                parsed = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise CapabilityError("invalid_rules", "Rules file is not valid JSON") from None
            return _rules_from_value(parsed, platform, version, digest, name)
    if isinstance(value, dict):
        if "rules" in value and isinstance(value["rules"], dict):
            parsed = value["rules"]
        elif "rules_snapshot" in value and isinstance(value["rules_snapshot"], dict):
            parsed = value["rules_snapshot"]
        elif "known" in value and value.get("known") is False:
            return {"known": False, "reason": value.get("reason") or "rules_unknown",
                    "rules": None, "digest": value.get("digest"),
                    "version": version or value.get("version"), "platform": platform}
        else:
            parsed = value
        return _rules_from_value(parsed, platform, version, None, None)
    raise CapabilityError("invalid_rules", "Rules must be a JSON object or file")


def _rules_from_value(parsed, platform, version, digest, name) -> dict:
    if not isinstance(parsed, dict):
        raise CapabilityError("invalid_rules", "Rules must be a JSON object")
    known_keys = {"platform", "version", "required_fields", "max_chars", "max_media",
                  "max_media_bytes", "allowed_media_types", "title_max_chars",
                  "body_max_chars", "body_max_bytes", "title_max_bytes", "required_media"}
    if set(parsed) - known_keys:
        raise CapabilityError("invalid_rules", "Rules contain unsupported keys")
    rule_platform = parsed.get("platform")
    if platform and rule_platform and rule_platform != platform:
        return {"known": False, "reason": "rules_platform_mismatch", "rules": None,
                "digest": digest, "version": version or parsed.get("version"),
                "platform": platform}
    canonical = json.dumps(parsed, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return {
        "known": True, "reason": None, "rules": parsed,
        "digest": _sha(canonical),
        "version": version or parsed.get("version"),
        "platform": rule_platform or platform, "source_name": name,
    }


def _publish_media(ctx, args: dict) -> dict:
    raw_items = args["items"]
    if isinstance(raw_items, str) and raw_items.startswith("step:"):
        raw_items, _ = _resolve_ref(raw_items, ctx.goal_inputs, ctx.step_outputs)
    if isinstance(raw_items, dict):
        raw_items = raw_items.get("items", [])
    if not isinstance(raw_items, list):
        raise CapabilityError("invalid_input", "items must be a list")
    rules_info = _load_rules(ctx, args.get("rules"), args.get("platform"))
    rules = rules_info["rules"] if rules_info["known"] else None
    if rules is not None and isinstance(rules.get("max_media"), int) and len(raw_items) > rules["max_media"]:
        raise CapabilityError("limit_exceeded", "Media count exceeds platform limit")
    verified = []
    for entry in raw_items:
        raw = entry.get("path") if isinstance(entry, dict) else entry
        raw = _resolve_path_arg(ctx, raw)
        verified.append(_verify_media_file(ctx, raw, rules))
    return {"items": verified, "count": len(verified), "valid": True,
            "rules": {"known": rules_info["known"], "reason": rules_info["reason"],
                      "version": rules_info["version"], "digest": rules_info["digest"]}}


# ---------------------------------------------------------------------------
# Local manuscript package


def _slug(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "")).strip("._")
    return cleaned[:48] or "manuscript"


def _publish_package(ctx, args: dict) -> dict:
    manuscript_raw = _resolve_path_arg(ctx, args["manuscript"])
    name, data, digest = _read_regular(ctx, manuscript_raw)
    try:
        body_text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise CapabilityError("unsupported_format", "Manuscript is not valid UTF-8 text") from None
    platform = args["platform"]
    account = args["account"]
    manuscript_id = str(args.get("manuscript_id") or "")
    version = str(args.get("version") or "1")
    title = args.get("title") or ""
    now = _now_epoch(ctx, args.get("now"))
    scheduled = validate_schedule_time(args["scheduled_local"], args["timezone"], now=now)
    rules_info = _load_rules(ctx, args.get("rules"), platform, args.get("rules_version"))
    rules = rules_info["rules"] if rules_info["known"] else None
    raw_media = args.get("media") or []
    if isinstance(raw_media, str) and raw_media.startswith("step:"):
        raw_media, _ = _resolve_ref(raw_media, ctx.goal_inputs, ctx.step_outputs)
    if isinstance(raw_media, dict):
        raw_media = raw_media.get("items", [])
    if not isinstance(raw_media, list):
        raise CapabilityError("invalid_input", "media must be a list")
    media = []
    for entry in raw_media:
        raw = entry.get("path") if isinstance(entry, dict) else entry
        raw = _resolve_path_arg(ctx, raw)
        # Platform rule limits are evaluated by preflight and reported as
        # issues; package creation only verifies the actual file bytes/type.
        media.append(_verify_media_file(ctx, raw, None))
    base = ctx.run_dir / "packages" / f"{_slug(platform)}_{_slug(account)}_{_slug(manuscript_id or digest[:8])}"
    if base.is_symlink():
        raise CapabilityError("path_not_allowed", "Package path is a symlink")
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    body_file = base / "body.txt"
    if body_file.is_symlink():
        raise CapabilityError("path_not_allowed", "Package body path is a symlink")
    body_file.write_bytes(data)
    manifest = {
        "package_version": 1,
        "platform": platform,
        "account": account,
        "manuscript_id": manuscript_id,
        "manuscript_version": version,
        "title": title,
        "source_name": name,
        "source_sha256": digest,
        "body_sha256": digest,
        "body_bytes": len(data),
        "body_chars": len(body_text),
        "body_file": "body.txt",
        "media": media,
        "media_digest": _media_digest(media),
        "scheduled_local": scheduled["local"],
        "scheduled_timezone": scheduled["timezone"],
        "scheduled_offset": scheduled["offset"],
        "scheduled_utc": scheduled["utc"],
        "scheduled_epoch": scheduled["epoch"],
        "scheduled_cross_day": scheduled["cross_day"],
        "scheduled_in_past": scheduled["in_past"],
        "scheduled_warnings": scheduled["warnings"],
        "rules": {"known": rules_info["known"], "reason": rules_info["reason"],
                  "version": rules_info["version"], "digest": rules_info["digest"]},
        "rules_snapshot": rules,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "original_modified": False,
        "write_permit": "none",
    }
    manifest_file = base / "manifest.json"
    if manifest_file.is_symlink():
        raise CapabilityError("path_not_allowed", "Package manifest path is a symlink")
    payload = json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
    manifest_file.write_bytes(payload)
    manifest["manifest_sha256"] = _sha(payload)
    manifest["manifest_path"] = str(manifest_file.relative_to(ctx.home))
    return manifest


def _media_digest(media: list[dict]) -> str:
    canonical = [
        {"name": item.get("name"), "mime": item.get("mime"),
         "bytes": item.get("bytes"), "sha256": item.get("sha256")}
        for item in media
    ]
    return _sha(json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode("utf-8"))


# ---------------------------------------------------------------------------
# Ledger for verification snapshots and remote observations


def _ledger_path(ctx) -> Path:
    return ctx.home / "runtime" / "publish" / "ledger.json"


def _load_ledger(ctx) -> dict:
    path = _ledger_path(ctx)
    if not path.exists():
        return {"verifications": {}, "latest": {}, "observations": {}, "item_state": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise CapabilityError("ledger_unavailable", "Publish ledger cannot be read") from None
    if not isinstance(data, dict):
        raise CapabilityError("ledger_unavailable", "Publish ledger is invalid")
    for key in ("verifications", "latest", "observations", "item_state"):
        data.setdefault(key, {})
    return data


def _save_ledger(ctx, ledger: dict) -> None:
    path = _ledger_path(ctx)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f"ledger.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(ledger, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Preflight


def _load_package(ctx, value) -> dict:
    if isinstance(value, str):
        if value.startswith("step:"):
            value, _ = _resolve_ref(value, ctx.goal_inputs, ctx.step_outputs)
        elif value.startswith("ref:"):
            value, _ = _resolve_ref(value, ctx.goal_inputs, ctx.step_outputs)
        if isinstance(value, str):
            name, data, _ = _read_regular(ctx, value)
            try:
                value = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise CapabilityError("invalid_format", "Package manifest is not valid JSON") from None
    if isinstance(value, dict):
        if isinstance(value.get("manifest"), dict):
            return value["manifest"]
        if "body_sha256" in value and "platform" in value:
            return value
    raise CapabilityError("invalid_input", "A manuscript package manifest is required")


def _preflight_snapshot(manifest: dict, rules_info: dict, rules_version) -> str:
    snapshot = {
        "platform": manifest.get("platform"),
        "account": manifest.get("account"),
        "manuscript_id": manifest.get("manuscript_id"),
        "manuscript_version": manifest.get("manuscript_version"),
        "title": manifest.get("title"),
        "body_sha256": manifest.get("body_sha256"),
        "media_digest": manifest.get("media_digest"),
        "media": manifest.get("media") or [],
        "scheduled_local": manifest.get("scheduled_local"),
        "scheduled_timezone": manifest.get("scheduled_timezone"),
        "scheduled_utc": manifest.get("scheduled_utc"),
        "rules_digest": rules_info.get("digest"),
        "rules_version": rules_version,
    }
    if "body_max_bytes" in (rules_info.get("rules") or {}):
        snapshot["body_bytes"] = manifest.get("body_bytes")
    return _sha(json.dumps(snapshot, sort_keys=True, ensure_ascii=False).encode("utf-8"))


def _publish_preflight(ctx, args: dict) -> dict:
    manifest = _load_package(ctx, args["package"])
    platform = manifest.get("platform")
    account = manifest.get("account")
    if args.get("rules") is not None:
        rules_info = _load_rules(ctx, args.get("rules"), platform, args.get("rules_version"))
    else:
        stored = manifest.get("rules") or {}
        if stored.get("known") is False:
            rules_info = {"known": False, "reason": stored.get("reason") or "rules_unknown",
                          "rules": None, "digest": stored.get("digest"),
                          "version": args.get("rules_version") or stored.get("version"),
                          "platform": platform}
        else:
            rules_info = _load_rules(
                ctx, manifest.get("rules_snapshot") if manifest.get("rules_snapshot") is not None
                else {"known": False, "reason": "rules_unknown"},
                platform, args.get("rules_version") or stored.get("version"))
    rules = rules_info["rules"] if rules_info["known"] else None
    rules_version = rules_info.get("version")
    missing, issues, uncertainties = [], [], []
    if rules is None:
        uncertainties.append(rules_info.get("reason") or "rules_unknown")
        status = "unverified"
    else:
        available = {
            "title": manifest.get("title"),
            "body": manifest.get("body_sha256"),
            "media": manifest.get("media") or None,
            "account": account,
            "manuscript_id": manifest.get("manuscript_id") or None,
            "scheduled_time": manifest.get("scheduled_utc"),
            "platform": platform,
        }
        required = rules.get("required_fields") or []
        if not isinstance(required, list):
            raise CapabilityError("invalid_rules", "required_fields must be a list")
        for field in required:
            if field not in available:
                uncertainties.append(f"unknown_required_field:{field}")
            elif available[field] in (None, "", []):
                missing.append(field)
        body_chars = manifest.get("body_chars")
        if "max_chars" in rules:
            if not isinstance(rules["max_chars"], int) or rules["max_chars"] < 1:
                raise CapabilityError("invalid_rules", "max_chars must be a positive integer")
            if isinstance(body_chars, int) and body_chars > rules["max_chars"]:
                issues.append({"code": "exceeds_max_chars", "field": "body",
                               "actual": body_chars, "limit": rules["max_chars"]})
        elif "body_max_chars" not in rules and "body_max_bytes" not in rules:
            uncertainties.append("max_chars_unknown")
        if "body_max_chars" in rules and isinstance(body_chars, int) and body_chars > rules["body_max_chars"]:
            issues.append({"code": "exceeds_body_max_chars", "field": "body",
                           "actual": body_chars, "limit": rules["body_max_chars"]})
        title = manifest.get("title") or ""
        if "title_max_chars" in rules and len(title) > rules["title_max_chars"]:
            issues.append({"code": "exceeds_title_max_chars", "field": "title",
                           "actual": len(title), "limit": rules["title_max_chars"]})
        # Platform limits may be UTF-8 bytes rather than Unicode characters.
        # The package records exact encoded body bytes; do not infer them from
        # a character count or silently pass a legacy manifest without bytes.
        missing_byte_count = False
        for rule_key, field, actual in (
                ("body_max_bytes", "body", manifest.get("body_bytes")),
                ("title_max_bytes", "title", len(title.encode("utf-8")))):
            if rule_key not in rules:
                continue
            limit = rules[rule_key]
            if type(limit) is not int or limit < 1:
                raise CapabilityError("invalid_rules", f"{rule_key} must be a positive integer")
            if type(actual) is not int or actual < 0:
                uncertainties.append(f"{field}_bytes_unknown")
                missing_byte_count = True
            elif actual > limit:
                issues.append({"code": f"exceeds_{rule_key}", "field": field,
                               "actual": actual, "limit": limit})
        media = manifest.get("media") or []
        if "max_media" in rules:
            if not isinstance(rules["max_media"], int) or rules["max_media"] < 0:
                raise CapabilityError("invalid_rules", "max_media must be a nonnegative integer")
            if len(media) > rules["max_media"]:
                issues.append({"code": "exceeds_max_media", "field": "media",
                               "actual": len(media), "limit": rules["max_media"]})
        else:
            uncertainties.append("max_media_unknown")
        if "min_media" in rules and len(media) < rules["min_media"]:
            issues.append({"code": "below_min_media", "field": "media",
                           "actual": len(media), "limit": rules["min_media"]})
        if "max_media_bytes" in rules:
            for item in media:
                if isinstance(item.get("bytes"), int) and item["bytes"] > rules["max_media_bytes"]:
                    issues.append({"code": "media_exceeds_max_bytes", "field": item.get("name"),
                                   "actual": item["bytes"], "limit": rules["max_media_bytes"]})
        else:
            uncertainties.append("max_media_bytes_unknown")
        allowed_types = rules.get("allowed_media_types")
        if isinstance(allowed_types, list) and allowed_types:
            for item in media:
                if item.get("mime") not in allowed_types:
                    issues.append({"code": "media_type_not_allowed", "field": item.get("name"),
                                   "actual": item.get("mime"), "limit": allowed_types})
        elif "allowed_media_types" not in rules:
            uncertainties.append("allowed_media_types_unknown")
        if manifest.get("scheduled_in_past"):
            issues.append({"code": "scheduled_in_past", "field": "scheduled_time",
                           "actual": manifest.get("scheduled_utc"), "limit": None})
        status = "issues" if (missing or issues) else ("unverified" if missing_byte_count else "passed")
    snapshot_key = _preflight_snapshot(manifest, rules_info, rules_version)
    scope = f"{platform}|{manifest.get('manuscript_id') or manifest.get('body_sha256', '')[:16]}"
    ledger = _load_ledger(ctx)
    existing = ledger["verifications"].get(snapshot_key)
    if existing is not None:
        result = dict(existing)
        result.update({"idempotent": True, "previous_invalidated": None, "diff": None,
                       "write_permit": "none", "remote_draft_created": False})
        return result
    version = 1
    previous = ledger["latest"].get(scope)
    previous_id = None
    diff = None
    if previous and previous in ledger["verifications"]:
        previous_record = ledger["verifications"][previous]
        previous_id = previous_record.get("id")
        version = int(previous_record.get("version", 1)) + 1
        current = {
            "platform": platform, "account": account,
            "manuscript_id": manifest.get("manuscript_id"),
            "manuscript_version": manifest.get("manuscript_version"),
            "body_sha256": manifest.get("body_sha256"),
            "media_digest": manifest.get("media_digest"),
            "scheduled_utc": manifest.get("scheduled_utc"),
            "scheduled_timezone": manifest.get("scheduled_timezone"),
            "rules_digest": rules_info.get("digest"),
            "rules_version": rules_version,
        }
        changed = {}
        for field, after in current.items():
            before = previous_record.get(field)
            if before != after:
                changed[field] = {"before": before, "after": after}
        diff = {"changed": changed, "changed_fields": sorted(changed)}
        previous_record["valid"] = False
        previous_record["superseded_by"] = None
    record = {
        "id": f"v{len(ledger['verifications']) + 1}",
        "version": version,
        "snapshot_digest": snapshot_key,
        "platform": platform,
        "account": account,
        "manuscript_id": manifest.get("manuscript_id"),
        "manuscript_version": manifest.get("manuscript_version"),
        "title": manifest.get("title"),
        "body_sha256": manifest.get("body_sha256"),
        "media_digest": manifest.get("media_digest"),
        "scheduled_utc": manifest.get("scheduled_utc"),
        "scheduled_timezone": manifest.get("scheduled_timezone"),
        "rules_digest": rules_info.get("digest"),
        "rules_version": rules_version,
        "rules_known": rules_info["known"],
        "status": status,
        "missing": missing,
        "issues": issues,
        "uncertainties": uncertainties,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "valid": True,
        "superseded_by": None,
    }
    if previous_id is not None:
        ledger["verifications"][previous]["superseded_by"] = record["id"]
    ledger["verifications"][snapshot_key] = record
    ledger["latest"][scope] = snapshot_key
    _save_ledger(ctx, ledger)
    result = dict(record)
    result.update({
        "idempotent": False,
        "previous_invalidated": previous_id,
        "diff": diff,
        "write_permit": "none",
        "remote_draft_created": False,
        "verification_count": len(ledger["verifications"]),
    })
    return result


# ---------------------------------------------------------------------------
# Read-only reconciliation


def _normalize_remote(value, ctx) -> dict:
    if isinstance(value, str):
        if value.startswith("step:"):
            value, _ = _resolve_ref(value, ctx.goal_inputs, ctx.step_outputs)
        elif value.startswith("ref:"):
            value, _ = _resolve_ref(value, ctx.goal_inputs, ctx.step_outputs)
        if isinstance(value, str):
            name, data, _ = _read_regular(ctx, value)
            try:
                value = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise CapabilityError("invalid_format", "Remote snapshot is not valid JSON") from None
    if isinstance(value, list):
        return {"items": value, "complete": True, "error": None, "fetched_at": None}
    if isinstance(value, dict):
        if "items" in value and isinstance(value["items"], list):
            return value
        raise CapabilityError("invalid_format", "Remote snapshot needs an items list")
    raise CapabilityError("invalid_input", "Remote records must be a list or snapshot")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _fetch_readonly(ctx, url: str) -> dict:
    if not getattr(ctx, "allow_network", False) or not getattr(ctx, "publish_endpoints", ()):
        raise CapabilityError("network_not_allowed", "Read-only publishing network is not enabled")
    if not isinstance(url, str) or not url.strip():
        raise CapabilityError("invalid_endpoint", "Endpoint must be a nonempty URL")
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise CapabilityError("invalid_endpoint", "Endpoint must be an http(s) URL")
    origin = f"{parts.scheme}://{parts.netloc}".lower()
    allowed = {str(item).rstrip("/").lower() for item in ctx.publish_endpoints}
    if origin not in allowed:
        raise CapabilityError("network_not_allowed", "Endpoint origin is not approved")
    request = urllib.request.Request(
        url.strip(), method="GET",
        headers={"Accept": "application/json", "User-Agent": "Vardnox-ReadOnly/1"})
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=10) as response:
            if response.status != 200:
                raise CapabilityError("remote_unavailable", "Remote query failed")
            ctype = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                raise CapabilityError("invalid_format", "Remote response is not JSON")
            data = response.read(1_000_001)
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise CapabilityError("rate_limited", "Remote query was rate limited",
                                  retryable=True) from None
        if exc.code in (401, 403):
            raise CapabilityError("permission_denied", "Remote query has no permission") from None
        if 300 <= exc.code < 400:
            raise CapabilityError("redirect_blocked", "Remote redirects are not followed") from None
        raise CapabilityError("remote_unavailable", "Remote query failed") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise CapabilityError("disconnected", "Remote query disconnected",
                              retryable=True) from None
    if len(data) > 1_000_000:
        raise CapabilityError("response_too_large", "Remote response is too large")
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise CapabilityError("invalid_format", "Remote response is not valid JSON") from None
    if isinstance(parsed, list):
        return {"items": parsed, "complete": True, "error": None, "fetched_at": None}
    if isinstance(parsed, dict) and isinstance(parsed.get("items"), list):
        return parsed
    raise CapabilityError("invalid_format", "Remote response needs an items list")


def _normalize_planned(value, ctx) -> list[dict]:
    if isinstance(value, str):
        if value.startswith("step:"):
            value, _ = _resolve_ref(value, ctx.goal_inputs, ctx.step_outputs)
        elif value.startswith("ref:"):
            value, _ = _resolve_ref(value, ctx.goal_inputs, ctx.step_outputs)
        if isinstance(value, str):
            name, data, _ = _read_regular(ctx, value)
            try:
                value = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise CapabilityError("invalid_format", "Planned items are not valid JSON") from None
    if isinstance(value, dict):
        if isinstance(value.get("items"), list):
            value = value["items"]
        elif "body_sha256" in value and "platform" in value:
            value = [value]
        else:
            raise CapabilityError("invalid_input", "Planned items need a list or package manifest")
    if not isinstance(value, list):
        raise CapabilityError("invalid_input", "Planned items must be a list")
    items = []
    for entry in value:
        if not isinstance(entry, dict):
            raise CapabilityError("invalid_input", "Each planned item must be an object")
        platform = entry.get("platform")
        account = entry.get("account")
        if not isinstance(platform, str) or not platform or not isinstance(account, str) or not account:
            raise CapabilityError("invalid_input", "Planned item needs platform and account")
        planned_utc = entry.get("scheduled_utc") or entry.get("planned_utc")
        if not isinstance(planned_utc, str) or not planned_utc:
            raise CapabilityError("invalid_input", "Planned item needs a planned time")
        normalized = dict(entry)
        normalized["planned_utc"] = planned_utc
        normalized["item_key"] = entry.get("key") or entry.get("item_key") or (
            f"{platform}:{account}:{entry.get('manuscript_id') or entry.get('body_sha256', '')[:12]}")
        items.append(normalized)
    return items


def _epoch(value) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return _parse_iso_instant(value).timestamp()
    except CapabilityError:
        return None


def _media_shas(value) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        return None
    result = []
    for item in value:
        if isinstance(item, str):
            result.append(item)
        elif isinstance(item, dict) and isinstance(item.get("sha256"), str):
            result.append(item["sha256"])
        else:
            return None
    return sorted(result)


def _evaluate_match(item: dict, record: dict, *, matched_by: str, fetched_at: str) -> dict:
    base = {
        "item_key": item["item_key"], "platform": item["platform"],
        "account": item["account"], "manuscript_id": item.get("manuscript_id"),
        "remote_id": record.get("remote_id"), "matched_by": matched_by,
        "planned_utc": item["planned_utc"], "fetched_at": fetched_at,
        "remote_url": record.get("url"),
    }
    record_body = record.get("body_sha256")
    item_body = item.get("body_sha256")
    if not isinstance(record_body, str) or not record_body:
        return {**base, "status": "unknown", "reason": "missing_body_evidence"}
    if item_body and record_body != item_body:
        return {**base, "status": "conflict", "reason": "body_mismatch",
                "evidence": {"remote_body_sha256": record_body,
                             "planned_body_sha256": item_body}}
    item_media = _media_shas(item.get("media"))
    record_media = _media_shas(record.get("media"))
    if item_media:
        if record_media is None:
            return {**base, "status": "unknown", "reason": "missing_media_evidence"}
        if record_media != item_media:
            return {**base, "status": "conflict", "reason": "media_mismatch",
                    "evidence": {"remote_media": record_media, "planned_media": item_media}}
    remote_status = record.get("status")
    if remote_status == "withdrawn":
        return {**base, "status": "withdrawn", "reason": None,
                "evidence": {"remote_status": "withdrawn"}}
    if remote_status not in ("published", "scheduled"):
        return {**base, "status": "unknown", "reason": "unknown_remote_status"}
    actual_text = record.get("published_at") if remote_status == "published" else record.get("scheduled_at")
    actual_epoch = _epoch(actual_text)
    if actual_epoch is None:
        return {**base, "status": "unknown", "reason": "missing_time_evidence"}
    planned_epoch = _epoch(item["planned_utc"])
    delta = int(round(actual_epoch - planned_epoch)) if planned_epoch is not None else None
    tz_name = item.get("scheduled_timezone") or item.get("timezone") or "UTC"
    try:
        zone = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        zone = timezone.utc
    planned_dt = datetime.fromtimestamp(planned_epoch, tz=zone) if planned_epoch is not None else None
    actual_dt = datetime.fromtimestamp(actual_epoch, tz=zone)
    cross_day = bool(planned_dt and planned_dt.date() != actual_dt.date())
    result = {
        **base,
        "status": "published" if remote_status == "published" else "scheduled",
        "counts_as_published": remote_status == "published",
        "reason": None,
        "actual_utc": _iso_utc(datetime.fromtimestamp(actual_epoch, tz=timezone.utc)),
        "actual_local": actual_dt.strftime("%Y-%m-%d %H:%M"),
        "delta_seconds": delta,
        "cross_day": cross_day,
        "evidence": {"remote_status": remote_status, "remote_body_sha256": record_body,
                     "remote_media": record_media},
    }
    return result


def _reconcile_one(item: dict, records: list[dict], *, complete: bool, reason: str | None,
                   delayed_visibility: bool, fetched_at: str) -> dict:
    platform, account = item["platform"], item["account"]
    scoped = [r for r in records if isinstance(r, dict)
              and r.get("platform") == platform and r.get("account") == account]
    base = {"item_key": item["item_key"], "platform": platform, "account": account,
            "manuscript_id": item.get("manuscript_id"), "planned_utc": item["planned_utc"],
            "fetched_at": fetched_at}
    if reason is not None:
        return {**base, "status": "unknown", "reason": reason, "remote_id": None}
    remote_id = item.get("remote_id")
    if remote_id is not None:
        matches = [r for r in scoped if r.get("remote_id") == remote_id]
        if len(matches) == 1:
            return _evaluate_match(item, matches[0], matched_by="id", fetched_at=fetched_at)
        if len(matches) > 1:
            return {**base, "status": "ambiguous", "reason": "duplicate_remote_id",
                    "candidates": [r.get("remote_id") for r in matches]}
        if complete and not delayed_visibility:
            return {**base, "status": "not_found", "reason": None, "remote_id": None}
        return {**base, "status": "unknown", "remote_id": None,
                "reason": "delayed_visibility" if delayed_visibility else "incomplete_query"}
    # No remote id: content + media + time window candidates.
    candidates = []
    window = item.get("match_window_seconds", 172800)
    planned_epoch = _epoch(item["planned_utc"])
    for record in scoped:
        record_body = record.get("body_sha256")
        if not isinstance(record_body, str) or not record_body:
            continue
        if item.get("body_sha256") and record_body != item["body_sha256"]:
            continue
        item_media = _media_shas(item.get("media"))
        record_media = _media_shas(record.get("media"))
        if item_media and record_media != item_media:
            continue
        if planned_epoch is not None:
            actual = _epoch(record.get("published_at") or record.get("scheduled_at"))
            if actual is not None and abs(actual - planned_epoch) > window:
                continue
        candidates.append(record)
    if len(candidates) == 1:
        return _evaluate_match(item, candidates[0], matched_by="content", fetched_at=fetched_at)
    if len(candidates) > 1:
        return {**base, "status": "ambiguous", "reason": "multiple_content_candidates",
                "candidates": [{"remote_id": r.get("remote_id"), "status": r.get("status"),
                                "published_at": r.get("published_at"),
                                "url": r.get("url")} for r in candidates]}
    if complete and not delayed_visibility:
        return {**base, "status": "not_found", "reason": None, "remote_id": None}
    return {**base, "status": "unknown", "remote_id": None,
            "reason": "delayed_visibility" if delayed_visibility else "incomplete_query"}


def _publish_reconcile(ctx, args: dict) -> dict:
    items = _normalize_planned(args["planned"], ctx)
    now = _now_epoch(ctx, args.get("now"))
    fetch_error = None
    remote_source = None
    if args.get("endpoint"):
        try:
            remote = _fetch_readonly(ctx, args["endpoint"])
            remote_source = "endpoint"
        except CapabilityError as exc:
            if exc.code in ("network_not_allowed", "invalid_endpoint", "redirect_blocked"):
                raise
            remote = {"items": [], "complete": False, "error": exc.code}
            remote_source = "endpoint"
    else:
        remote = _normalize_remote(args["remote"], ctx)
        remote_source = "snapshot"
    error = remote.get("error")
    if error:
        fetch_error = str(error)
    missing_pages = bool(remote.get("missing_pages")) or remote.get("complete") is False
    complete = error is None and not missing_pages
    reason = fetch_error or ("incomplete_query" if missing_pages else None)
    delayed_visibility = bool(remote.get("delayed_visibility"))
    fetched_text = args.get("fetched_at") or remote.get("fetched_at")
    fetched_epoch = _epoch(fetched_text) if fetched_text else now
    fetched_at = (_iso_utc(datetime.fromtimestamp(fetched_epoch, tz=timezone.utc))
                  if fetched_epoch is not None else _iso_utc(datetime.now(timezone.utc)))
    records = remote.get("items") if isinstance(remote.get("items"), list) else []
    ledger = _load_ledger(ctx)
    results = []
    suppressed = 0
    for item in items:
        result = _reconcile_one(item, records, complete=complete, reason=reason,
                                delayed_visibility=delayed_visibility, fetched_at=fetched_at)
        key = item["item_key"]
        previous = ledger["item_state"].get(key)
        if (previous and result["status"] == "published"
                and previous.get("status") in ("not_found", "unknown")
                and previous.get("fetched_epoch") is not None
                and result.get("actual_utc")
                and _epoch(result["actual_utc"]) is not None
                and _epoch(result["actual_utc"]) <= previous["fetched_epoch"]):
            result["late_visible"] = True
            result["late_attributed_to"] = key
        obs_digest = _sha(json.dumps({
            "item_key": key, "planned": item.get("planned_utc"),
            "body_sha256": item.get("body_sha256"), "remote_id": item.get("remote_id"),
            "status": result.get("status"), "remote_id_found": result.get("remote_id"),
            "actual_utc": result.get("actual_utc"), "reason": result.get("reason"),
            "query_complete": complete,
        }, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        if obs_digest in ledger["observations"]:
            suppressed += 1
            result["duplicate_suppressed"] = True
        else:
            result["duplicate_suppressed"] = False
            ledger["observations"][obs_digest] = {
                "item_key": key, "status": result.get("status"),
                "remote_id": result.get("remote_id"), "fetched_at": fetched_at,
                "planned_utc": item.get("planned_utc"),
                "late_visible": bool(result.get("late_visible")),
            }
        ledger["item_state"][key] = {
            "status": result.get("status"), "fetched_at": fetched_at,
            "fetched_epoch": fetched_epoch, "remote_id": result.get("remote_id"),
        }
        results.append(result)
    _save_ledger(ctx, ledger)
    return {
        "items": results,
        "count": len(results),
        "query_complete": complete,
        "reason": reason,
        "remote_source": remote_source,
        "fetched_at": fetched_at,
        "delayed_visibility": delayed_visibility,
        "duplicates_suppressed": suppressed,
        "observation_count": len(ledger["observations"]),
        "auto_retry_or_resend": False,
        "write_actions": [],
    }
