"""Portable user data. Native harness settings and credentials stay outside."""

import json
import os
import shutil
import stat
from pathlib import Path

DEFAULT_HARNESS = "codex"


def resolve_harness_executable(command: str) -> str:
    """Validate an explicit local executable and return the absolute path to record."""
    if not isinstance(command, str) or not command.strip():
        raise ValueError("--harness-executable must be a nonempty string")
    command = command.strip()
    if "/" in command:
        path = Path(command).expanduser()
        if not path.is_absolute():
            raise ValueError("Use an absolute path or a command on PATH for --harness-executable")
        if not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError(f"Harness executable missing or not executable: {command}")
        return str(path)
    found = shutil.which(command)
    if not found or not os.path.isfile(found):
        raise ValueError(f"Harness executable missing or not executable: {command}")
    return os.path.abspath(found)


def _default_config(executable: str) -> str:
    # TOML accepts Unicode scalars, but not JSON's UTF-16 surrogate pairs or raw DEL.
    quoted = json.dumps(executable, ensure_ascii=False).replace("\x7f", "\\u007f")
    return (
        "execution_enabled = false\n"
        "timeout_seconds = 120\n\n"
        "[harness]\n"
        'name = "codex"\n'
        f"executable = {quoted}\n\n"
        "[browser]\n"
        "enabled = false\n"
        '# mode = "slack_dm"  # required with [slack].enabled; restricted single-page reader\n'
        '# allowed_origins = ["https://example.com"]\n'
        "headless = true\n"
        "max_concurrent_sessions = 1\n"
        "navigation_timeout_seconds = 30\n"
        "idle_timeout_seconds = 300\n\n"
        "[policy]\n"
        "failure_threshold = 3\n"
        "daily_call_limit = 10\n\n"
        "[limits]\n"
        "memory_max_mb = 512\n"
        "cpu_quota_percent = 100\n"
        "tasks_max = 64\n"
        "nofile = 1024\n"
        "fsize_mb = 64\n"
        "log_interval_seconds = 10\n"
        "log_burst = 200\n\n"
        "[slack]\n"
        "enabled = false\n"
        '# app_id = "A..."\n'
        '# team_id = "T..."\n'
        '# user_id = "U..."\n'
        '# channel_ids = ["C..."]\n'
        '# channel_results = false\n'
    )


def ensure_private_home(home: Path) -> None:
    """Protect the data tree before using its configuration or stored tasks."""
    directory = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.geteuid():
            raise PermissionError("Vardnox data directory must be owned by the current user")
        if stat.S_IMODE(info.st_mode) != 0o700:
            os.fchmod(directory, 0o700)
    finally:
        os.close(directory)


def initialize(home: Path, *, harness_executable: str | None = None) -> dict:
    config_path = home / "config.toml"
    executable = DEFAULT_HARNESS
    if config_path.exists():
        if harness_executable is not None:
            raise ValueError("config.toml already exists; edit [harness] there instead")
    elif harness_executable is not None:
        executable = resolve_harness_executable(harness_executable)
    else:
        detected = shutil.which(DEFAULT_HARNESS)
        if detected and os.path.isfile(detected):
            executable = os.path.abspath(detected)

    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    ensure_private_home(home)
    for name in ("constitution/domains", "identity", "memory", "goals", "tasks",
                 "workspaces", "skills", "runtime"):
        (home / name).mkdir(parents=True, exist_ok=True)

    defaults = {
        "config.toml": _default_config(executable),
        "constitution/CONSTITUTION.md": "Work only on the requested task. Report uncertainty.\n",
        "identity/IDENTITY.md": "You are my personal assistant.\n",
        "identity/USER.md": "",
        "goals/GOALS.md": "",
        "memory/MEMORY.md": "",
    }
    created = []
    for name, content in defaults.items():
        try:
            with (home / name).open("x", encoding="utf-8") as file:
                file.write(content)
        except FileExistsError:
            pass  # Re-initializing must preserve user edits.
        else:
            created.append(name)
    return {"home": home, "created": created, "config_created": "config.toml" in created}
