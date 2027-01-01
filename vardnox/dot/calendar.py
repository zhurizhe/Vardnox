"""Explicit IANA calendar calculations; never infer a timezone or DST fold."""

from datetime import datetime, timedelta
import math
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..core.schedule import _day_matches, normalize_cron, parse_cron


def zone(name):
    if not isinstance(name, str) or not name or name.startswith(('/', '.')):
        raise ValueError('invalid_timezone')
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError('invalid_timezone') from None


def number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError('invalid_timestamp')
    return float(value)


def local_stamp(value, timezone, fold=None):
    tz = zone(timezone)
    if fold is not None and (type(fold) is not int or fold not in (0, 1)):
        raise ValueError('invalid_fold')
    try:
        local = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        raise ValueError('invalid_local_time') from None
    if local.tzinfo is not None:
        raise ValueError('local_time_requires_naive_ISO')
    stamps = {}
    for candidate_fold in (0, 1):
        candidate = local.replace(tzinfo=tz, fold=candidate_fold)
        stamp = candidate.timestamp()
        if datetime.fromtimestamp(stamp, tz).replace(tzinfo=None) == local:
            stamps[candidate_fold] = stamp
    if not stamps:
        raise ValueError('nonexistent_local_time')
    if len(set(stamps.values())) > 1 and fold is None:
        raise ValueError('ambiguous_local_time_requires_fold')
    return stamps[fold if fold is not None else 0]


def next_due(kind, spec, timezone, after, fold=None):
    tz = zone(timezone)
    after = number(after)
    if kind == 'once':
        return local_stamp(spec, timezone, fold)
    if kind != 'cron':
        raise ValueError('invalid_schedule_kind')
    parsed = parse_cron(spec)
    start = datetime.fromtimestamp(after, tz).replace(tzinfo=None, second=0, microsecond=0)
    day = start.replace(hour=0, minute=0)
    for offset in range(366 * 400):
        current = day + timedelta(days=offset)
        if not _day_matches(parsed, current):
            continue
        for hour in parsed.hours:
            for minute in parsed.minutes:
                local = current.replace(hour=hour, minute=minute)
                if local < start:
                    continue
                stamp = local_stamp(local.isoformat(), timezone, fold)
                if stamp > after:
                    return stamp
    raise ValueError('no_calendar_occurrence')


def validate(kind, spec, timezone, after, fold=None):
    if not isinstance(spec, str) or not spec:
        raise ValueError('invalid_schedule_spec')
    normalized = normalize_cron(spec) if kind == 'cron' else spec
    return normalized, next_due(kind, normalized, timezone, after, fold)


def is_window(rule, stamp):
    stamp = number(stamp)
    if rule['kind'] == 'once':
        return stamp == local_stamp(rule['spec'], rule['timezone'], rule['fold'])
    local = datetime.fromtimestamp(stamp, zone(rule['timezone']))
    parsed = parse_cron(rule['spec'])
    return (local.second == 0 and local.microsecond == 0 and _day_matches(parsed, local)
            and local.hour in parsed.hours and local.minute in parsed.minutes
            and local_stamp(local.replace(tzinfo=None).isoformat(), rule['timezone'], rule['fold']) == stamp)
