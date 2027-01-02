"""Dedicated Codex route and OS boundary; no model client or agent loop here."""

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import sys
from urllib.parse import urlsplit, urlunsplit

from ..editions.app_server import AppServer, NativeError


def route(config: dict) -> dict:
    """Return public routing fields. ``free`` is the operator's hard-cap assertion."""
    spec = config.get("dot", {})
    if not isinstance(spec, dict) or type(spec.get("enabled", False)) is not bool:
        raise NativeError("invalid_config")
    model, url, billing = (spec.get(k) for k in ("model", "base_url", "billing"))
    if (not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", model)
            or not isinstance(url, str) or any(c.isspace() for c in url)):
        raise NativeError("invalid_route")
    try:
        parsed = urlsplit(url)
        port = parsed.port
        host = parsed.hostname
        if not host or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError
    except ValueError:
        raise NativeError("invalid_route") from None
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if parsed.scheme not in ("http", "https") or (parsed.scheme == "http" and not loopback):
        raise NativeError("invalid_route")
    if billing not in ("local", "free") or (billing == "local" and not loopback):
        raise NativeError("unsafe_billing")
    # Avoid DNS resolution for the local route.
    if host == "localhost":
        parsed = parsed._replace(netloc="127.0.0.1" + (f":{port}" if port else ""))
    return {"model": model, "base_url": urlunsplit(parsed).rstrip("/"), "billing": billing}


def _directory(path: Path) -> Path:
    if path.is_symlink():
        raise NativeError("unsafe_profile")
    path.mkdir(mode=0o700, exist_ok=True)
    if not path.is_dir() or path.stat().st_uid != os.getuid():
        raise NativeError("unsafe_profile")
    path.chmod(0o700)
    return path


def _launcher(executable: str, profile: Path, workspace: Path, scratch: Path, routing: dict):
    """Keep native file readers away from the trusted home, including its database."""
    if sys.platform == "darwin":
        if not os.path.isfile("/usr/bin/sandbox-exec"):
            raise NativeError("isolation_unavailable")
        quote = json.dumps
        reads = ("/System", "/usr/lib", "/usr/share/zoneinfo", "/private/var/db/timezone",
                 "/private/etc/ssl", "/private/etc/hosts", "/private/etc/resolv.conf")
        rules = ["(version 1)", "(deny default)", "(allow sysctl-read)",
                 "(allow file-map-executable)", "(allow process-info* (target self))",
                 "(allow mach-lookup)", "(allow signal (target self))",
                 "(allow ipc-posix-shm-read-data)",
                 '(allow user-preference-read (preference-domain "com.openai.codex"))',
                 "(allow file-read-metadata)",
                 '(allow file-read* (literal "/"))',
                 f"(allow process-exec (literal {quote(executable)}))",
                 f"(allow file-read* (literal {quote(executable)}))",
                 '(allow file-read* file-write* (literal "/dev/null") (literal "/dev/urandom") (literal "/dev/random"))']
        rules += [f"(allow file-read* (subpath {quote(p)}))" for p in reads]
        rules += [f"(allow file-read* file-write* (subpath {quote(str(p))}))"
                  for p in (profile, workspace, scratch)]
        if routing["billing"] == "local":
            parsed = urlsplit(routing["base_url"])
            endpoint = f"localhost:{parsed.port or (443 if parsed.scheme == 'https' else 80)}"
            rules.append(f"(allow network-outbound (remote tcp {quote(endpoint)}))")
        else:
            rules.append("(allow network-outbound)")
        return ("/usr/bin/sandbox-exec", "-p", "\n".join(rules))
    if sys.platform.startswith("linux"):
        bwrap = shutil.which("bwrap")
        if not bwrap:
            raise NativeError("isolation_unavailable")
        args = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc",
                "--unshare-uts", "--unshare-user", "--cap-drop", "ALL", "--proc", "/proc",
                "--dev", "/dev", "--tmpfs", "/tmp"]
        # Libraries and TLS/DNS support only; no host home, checkout, or user config.
        for path in ("/lib", "/lib64", "/usr/lib", "/usr/lib64", "/etc/ssl", "/etc/pki",
                     "/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/localtime"):
            if os.path.exists(path):
                args += ["--ro-bind", path, path]
        args += ["--ro-bind", executable, executable]
        for path in (profile, workspace, scratch):
            args += ["--bind", str(path), str(path)]
        return tuple(args) + ("--",)
    raise NativeError("isolation_unavailable")


def open_server(home: Path, config: dict, role: str, owner: str) -> AppServer:
    """Open one trusted role/owner's isolated native profile, with no implicit fallback."""
    routing = route(config)
    if config["dot"].get("enabled") is not True:
        raise NativeError("disabled")
    if role not in ("chat", "research", "development") or not isinstance(owner, str) or not owner:
        raise NativeError("invalid_owner")
    spec = config.get("harness", {})
    if not isinstance(spec, dict) or spec.get("name", "codex") != "codex":
        raise NativeError("invalid_harness")
    command = spec.get("executable", "codex")
    if not isinstance(command, str) or ("/" in command and not os.path.isabs(command)):
        raise NativeError("invalid_harness")
    executable = shutil.which(command)
    if not executable:
        raise NativeError("harness_unavailable")
    executable = str(Path(executable).resolve())
    key = getattr(config, "meter_credential", None) or os.environ.get("VARDNOX_DOT_KEY")
    if not key or "\n" in key or "\r" in key:
        raise NativeError("missing_credential")
    try:
        home = Path(home).resolve(strict=True)
        root = _directory(home / "dot-native")
        root = _directory(root / role)
        root = _directory(root / hashlib.sha256(owner.encode()).hexdigest())
        profile, workspace, scratch = (_directory(root / name) for name in ("profile", "work", "tmp"))
        target = profile / "config.toml"
        if target.is_symlink():
            raise NativeError("unsafe_profile")
        content = (f'model = {json.dumps(routing["model"])}\nmodel_provider = "dot"\n'
                   'approval_policy = "never"\nsandbox_mode = "read-only"\n'
                   '[model_providers.dot]\nname = "Dedicated Dot route"\nwire_api = "responses"\n'
                   f'base_url = {json.dumps(routing["base_url"])}\n'
                   'env_key = "VARDNOX_DOT_KEY"\nrequires_openai_auth = false\n'
                   'request_max_retries = 0\nstream_max_retries = 0\n')
        target.write_text(content)
        target.chmod(0o600)
        launcher = _launcher(executable, profile, workspace, scratch, routing)
        return AppServer(executable, profile, workspace,
                         {"VARDNOX_DOT_KEY": key, "TMPDIR": str(scratch), "NO_PROXY": "*"},
                         launcher=launcher)
    except OSError:
        raise NativeError("isolation_unavailable") from None
