"""Host resource limits rendered into the systemd user service unit."""

from dataclasses import dataclass

DEFAULTS = {
    "memory_max_mb": 512,
    "cpu_quota_percent": 100,
    "tasks_max": 64,
    "nofile": 1024,
    "fsize_mb": 64,
    "log_interval_seconds": 10,
    "log_burst": 200,
}

RANGES = {
    "memory_max_mb": (64, 65536),
    "cpu_quota_percent": (10, 6400),
    "tasks_max": (16, 4096),
    "nofile": (64, 1048576),
    "fsize_mb": (1, 65536),
    "log_interval_seconds": (1, 3600),
    "log_burst": (1, 10000),
}


@dataclass(frozen=True)
class Limits:
    memory_max_mb: int = DEFAULTS["memory_max_mb"]
    cpu_quota_percent: int = DEFAULTS["cpu_quota_percent"]
    tasks_max: int = DEFAULTS["tasks_max"]
    nofile: int = DEFAULTS["nofile"]
    fsize_mb: int = DEFAULTS["fsize_mb"]
    log_interval_seconds: int = DEFAULTS["log_interval_seconds"]
    log_burst: int = DEFAULTS["log_burst"]


def load_limits(config: dict) -> Limits:
    """Validate the optional [limits] table. Missing keys use documented defaults."""
    spec = config.get("limits", {})
    if not isinstance(spec, dict):
        raise ValueError("[limits] must be a table")
    unknown = spec.keys() - DEFAULTS.keys()
    if unknown:
        raise ValueError(f"Unexpected [limits] configuration key: {sorted(unknown)[0]}")
    values = {}
    for key, default in DEFAULTS.items():
        value = spec.get(key, default)
        low, high = RANGES[key]
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"limits.{key} must be an integer from {low} to {high}")
        values[key] = value
    return Limits(**values)


def unit_lines(limits: Limits) -> tuple[list[str], list[str]]:
    """Return ([Unit] lines, [Service] lines) for the systemd user unit."""
    unit: list[str] = []
    service = [
        f"MemoryMax={limits.memory_max_mb}M",
        f"CPUQuota={limits.cpu_quota_percent}%",
        f"TasksMax={limits.tasks_max}",
        f"LimitNOFILE={limits.nofile}",
        f"LimitFSIZE={limits.fsize_mb}M",
        f"LogRateLimitIntervalSec={limits.log_interval_seconds}s",
        f"LogRateLimitBurst={limits.log_burst}",
    ]
    return unit, service
