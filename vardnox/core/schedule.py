"""Recurring schedule expressions and next-run calculation (local time)."""

from dataclasses import dataclass
from datetime import datetime, timedelta

MIN_INTERVAL = 60
MAX_INTERVAL = 31536000
_SEARCH_DAYS = 146097 + 1  # Full 400-year Gregorian cycle, including the final day.


class CronError(ValueError):
    pass


@dataclass(frozen=True)
class CronSpec:
    minutes: tuple[int, ...]
    hours: tuple[int, ...]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    dom_star: bool
    dow_star: bool


def _parse_field(text: str, low: int, high: int, name: str, normalize=None) -> frozenset[int]:
    if not text:
        raise CronError(f"Empty cron field: {name}")
    values = set()
    for part in text.split(","):
        if not part:
            raise CronError(f"Invalid cron field {name}: {text!r}")
        base, sep, step_text = part.partition("/")
        step = 1
        if sep:
            if not step_text.isdigit() or int(step_text) < 1:
                raise CronError(f"Invalid cron step in {name}: {part!r}")
            step = int(step_text)
        if base == "*":
            start, end = low, high
        elif "-" in base:
            first, _, last = base.partition("-")
            if not (first.isdigit() and last.isdigit()):
                raise CronError(f"Invalid cron range in {name}: {part!r}")
            start, end = int(first), int(last)
            if start > end:
                raise CronError(f"Reversed cron range in {name}: {part!r}")
        elif base.isdigit():
            start = int(base)
            end = high if sep else start
        else:
            raise CronError(f"Invalid cron field {name}: {part!r}")
        if start < low or end > high:
            raise CronError(f"Cron {name} out of range: {part!r}")
        values.update(range(start, end + 1, step))
    if normalize is not None:
        values = {normalize(value) for value in values}
    return frozenset(values)


def parse_cron(expr: str) -> CronSpec:
    fields = expr.split()
    if len(fields) != 5:
        raise CronError("Cron expression must have 5 fields: minute hour day month weekday")
    minutes = _parse_field(fields[0], 0, 59, "minute")
    hours = _parse_field(fields[1], 0, 23, "hour")
    days = _parse_field(fields[2], 1, 31, "day")
    months = _parse_field(fields[3], 1, 12, "month")
    weekdays = _parse_field(fields[4], 0, 7, "weekday", normalize=lambda v: 0 if v == 7 else v)
    return CronSpec(
        minutes=tuple(sorted(minutes)),
        hours=tuple(sorted(hours)),
        days=days,
        months=months,
        weekdays=weekdays,
        dom_star=fields[2].startswith("*"),
        dow_star=fields[4].startswith("*"),
    )


def normalize_cron(expr: str) -> str:
    parse_cron(expr)
    return " ".join(expr.split())


def _day_matches(spec: CronSpec, day: datetime) -> bool:
    if day.month not in spec.months:
        return False
    dom_ok = day.day in spec.days
    dow_ok = (day.weekday() + 1) % 7 in spec.weekdays
    if not spec.dom_star and not spec.dow_star:
        return dom_ok or dow_ok
    return dom_ok and dow_ok


def next_cron(spec: CronSpec, after: float) -> float:
    """Return the first minute strictly after `after` matching the spec, in local time."""
    start = datetime.fromtimestamp(after).replace(second=0, microsecond=0) + timedelta(minutes=1)
    day = start.replace(hour=0, minute=0)
    for offset in range(_SEARCH_DAYS):
        current = day + timedelta(days=offset)
        if not _day_matches(spec, current):
            continue
        first_day = offset == 0
        for hour in spec.hours:
            if first_day and hour < start.hour:
                continue
            for minute in spec.minutes:
                if first_day and hour == start.hour and minute < start.minute:
                    continue
                candidate = current.replace(hour=hour, minute=minute)
                stamp = candidate.timestamp()
                if stamp <= after:
                    continue
                actual = datetime.fromtimestamp(stamp)
                if (actual.hour, actual.minute) != (hour, minute):
                    continue  # Nonexistent local time during a DST jump.
                return stamp
    raise CronError("Cron expression has no occurrence within 400 years")


def validate_every(seconds: int) -> int:
    if type(seconds) is not int or not MIN_INTERVAL <= seconds <= MAX_INTERVAL:
        raise ValueError(f"--every must be an integer from {MIN_INTERVAL} to {MAX_INTERVAL} seconds")
    return seconds


def initial_due(kind: str, spec: str, now: float) -> float:
    if kind == "every":
        return now + validate_every(int(spec))
    if kind == "cron":
        return next_cron(parse_cron(spec), now)
    raise ValueError(f"Unknown schedule kind: {kind}")


def advance_due(kind: str, spec: str, previous: float, now: float) -> float:
    if kind == "every":
        interval = validate_every(int(spec))
        steps = max(1, int((now - previous) // interval) + 1)
        return previous + steps * interval
    if kind == "cron":
        return next_cron(parse_cron(spec), now)
    raise ValueError(f"Unknown schedule kind: {kind}")
