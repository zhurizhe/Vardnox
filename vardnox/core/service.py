"""Manage the systemd user service for one Vardnox home."""

import os
import shutil
import subprocess
import sys
from contextlib import suppress
from pathlib import Path

from .governance import execution_timeout

SERVICE_NAME = "vardnox.service"
MARKER = "# Managed by vardnox service install"


def unit_path() -> Path:
    config_home = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(config_home) / "systemd/user" / SERVICE_NAME


def _systemctl_binary() -> str:
    binary = shutil.which("systemctl")
    if not binary:
        raise RuntimeError(
            "systemctl not found; service management currently supports systemd on Linux")
    return binary


def _call(*args: str) -> subprocess.CompletedProcess:
    binary = _systemctl_binary()
    try:
        return subprocess.run(
            [binary, "--user", *args], capture_output=True, text=True, timeout=15)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"systemctl {' '.join(args)} timed out") from None
    except OSError as exc:
        raise RuntimeError(f"Unable to run systemctl: {exc.strerror or exc}") from None


def _run(*args: str) -> None:
    result = _call(*args)
    if result.returncode:
        lines = (result.stderr or result.stdout).strip().splitlines()
        detail = lines[-1] if lines else f"exit {result.returncode}"
        raise RuntimeError(f"systemctl {' '.join(args)} failed: {detail}")


def _escape(value: str, *, dollars: bool) -> str:
    value = value.replace("%", "%%")
    if dollars:
        value = value.replace("$", "$$")
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _quote(value: str, *, dollars: bool = False) -> str:
    return f'"{_escape(value, dollars=dollars)}"'


def _exec_start(home: Path) -> tuple[str, list[str]]:
    invoked = Path(sys.argv[0]).resolve() if sys.argv and sys.argv[0] else None
    if invoked is not None and invoked.name == "vardnox" and os.access(invoked, os.X_OK):
        argv = [str(invoked), "--home", str(home), "work", "--execute"]
        return " ".join(_quote(arg, dollars=True) for arg in argv), []
    package_root = Path(__file__).resolve().parents[2]
    argv = [sys.executable, "-m", "vardnox", "--home", str(home), "work", "--execute"]
    return " ".join(_quote(arg, dollars=True) for arg in argv), [f"PYTHONPATH={package_root}"]


def render_unit(home: Path) -> str:
    exec_start, extra_env = _exec_start(home)
    path_value = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    environment = [f"Environment={_quote(f'PATH={path_value}')}"]
    environment.extend(f"Environment={_quote(item)}" for item in extra_env)
    lines = [
        MARKER,
        "[Unit]",
        "Description=Vardnox personal AI worker",
        "After=network-online.target",
        "Wants=network-online.target",
        "StartLimitIntervalSec=600",
        "StartLimitBurst=5",
        "",
        "[Service]",
        "Type=simple",
        f"WorkingDirectory={_quote(str(home / 'workspaces'))}",
        f"ExecStart={exec_start}",
        *environment,
        "Restart=on-failure",
        "RestartSec=30",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def install(home: Path, config: dict) -> str:
    execution_timeout(config)  # Requires explicit execution opt-in and a valid timeout.
    _systemctl_binary()  # Fail before writing anything when systemd is unavailable.
    path = unit_path()
    previous = path.read_bytes() if path.exists() else None
    if previous is not None and MARKER.encode("utf-8") not in previous:
        raise ValueError(f"{path} exists and is not managed by vardnox")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_unit(home), encoding="utf-8")
    path.chmod(0o644)
    try:
        _run("daemon-reload")
        _run("enable", "--now", SERVICE_NAME)
    except BaseException:
        if previous is None:
            with suppress(OSError):
                path.unlink()
        else:
            path.write_bytes(previous)
        with suppress(Exception):
            _run("daemon-reload")
        raise
    return str(path)


def status() -> list[str]:
    path = unit_path()
    lines = [f"Unit: {path}", f"Installed: {'yes' if path.is_file() else 'no'}"]
    if not path.is_file():
        return lines
    try:
        enabled = _call("is-enabled", SERVICE_NAME)
        active = _call("is-active", SERVICE_NAME)
    except RuntimeError as exc:
        lines.append(f"systemd: {exc}")
        return lines
    lines.append("Enabled: " + (enabled.stdout.strip() or "unknown"))
    lines.append("Active: " + (active.stdout.strip() or "unknown"))
    return lines


def uninstall() -> str:
    path = unit_path()
    if not path.is_file():
        raise ValueError("Service unit is not installed")
    if MARKER not in path.read_text(encoding="utf-8"):
        raise ValueError(f"{path} is not managed by vardnox")
    _run("disable", "--now", SERVICE_NAME)
    path.unlink()
    _run("daemon-reload")
    return str(path)
