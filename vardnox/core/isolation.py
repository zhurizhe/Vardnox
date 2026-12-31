"""Role isolation: run capability steps and the model adapter under separate
identities through configured launchers and a bounded JSON protocol.

The worker (trusted database writer) never falls back to in-process execution
when isolation is enabled: a missing or failing launcher stops the capability.
"""

from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import uuid

MAX_REQUEST_BYTES = 4 * 1024 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_ERR_CODE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
# Control fields a step subprocess may never set through its output.
RESERVED_OUTPUT_KEYS = frozenset({
    "task_id", "task", "run_id", "step_id", "goal_id", "approval", "approvals",
    "quota", "quota_pools", "destination", "delivery", "deliveries", "policy",
    "limits", "used", "budget", "charge", "settle", "reserve", "candidates",
    "candidate", "models", "route", "recipient", "channel", "thread_ts",
})


@dataclass(frozen=True)
class IsolationConfig:
    enabled: bool = False
    step_launcher: tuple[str, ...] = ()
    model_launcher: tuple[str, ...] = ()
    step_home: str = ""
    model_scratch: str = ""


def _launcher(value, name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or any(
            not isinstance(item, str) or not item.strip() or "\n" in item or "\r" in item
            for item in value):
        raise ValueError(f"isolation.{name} must be a nonempty list of command arguments")
    if not os.path.isabs(value[0]):
        raise ValueError(f"isolation.{name}[0] must be an absolute path")
    return tuple(value)


def _abs_path(value, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\n" in value:
        raise ValueError(f"isolation.{name} must be an absolute directory path")
    if not os.path.isabs(value):
        raise ValueError(f"isolation.{name} must be an absolute directory path")
    return value


def load_isolation_config(config: dict) -> IsolationConfig:
    spec = config.get("isolation", {})
    if not isinstance(spec, dict):
        raise ValueError("[isolation] must be a table")
    allowed = {"enabled", "step_launcher", "model_launcher", "step_home", "model_scratch"}
    unknown = spec.keys() - allowed
    if unknown:
        raise ValueError(f"Unexpected [isolation] configuration key: {sorted(unknown)[0]}")
    enabled = spec.get("enabled", False)
    if type(enabled) is not bool:
        raise ValueError("isolation.enabled must be a boolean")
    if not enabled:
        return IsolationConfig()
    if "step_launcher" not in spec:
        raise ValueError("isolation.step_launcher is required when isolation is enabled")
    if "model_launcher" not in spec:
        raise ValueError("isolation.model_launcher is required when isolation is enabled")
    if "step_home" not in spec:
        raise ValueError("isolation.step_home is required when isolation is enabled")
    if "model_scratch" not in spec:
        raise ValueError("isolation.model_scratch is required when isolation is enabled")
    return IsolationConfig(
        enabled=True,
        step_launcher=_launcher(spec["step_launcher"], "step_launcher"),
        model_launcher=_launcher(spec["model_launcher"], "model_launcher"),
        step_home=_abs_path(spec["step_home"], "step_home"),
        model_scratch=_abs_path(spec["model_scratch"], "model_scratch"),
    )


def launcher_ready(launcher) -> bool:
    return bool(launcher) and os.path.isabs(launcher[0]) and os.path.isfile(launcher[0]) \
        and os.access(launcher[0], os.X_OK)


def preflight(iso: IsolationConfig, *, step: bool = True, model: bool = True) -> None:
    """Fail closed when a configured isolation launcher is unavailable."""
    if not iso.enabled:
        return
    if step and not launcher_ready(iso.step_launcher):
        raise RuntimeError("Isolation step launcher is missing or not executable")
    if step and not os.path.isdir(iso.step_home):
        raise RuntimeError("Isolation step workspace directory is missing")
    if model and not launcher_ready(iso.model_launcher):
        raise RuntimeError("Isolation model launcher is missing or not executable")
    if model and not os.path.isdir(iso.model_scratch):
        raise RuntimeError("Isolation model scratch directory is missing")


def _run_launcher(launcher, payload: bytes, *, timeout: float, cwd: str | None):
    if not launcher_ready(launcher):
        raise OSError("launcher unavailable")
    try:
        return subprocess.run(
            list(launcher), input=payload, capture_output=True, timeout=max(1, timeout),
            cwd=cwd, start_new_session=True)
    except subprocess.TimeoutExpired:
        raise


def _parse_step_response(raw: bytes, max_bytes: int) -> tuple[dict, int]:
    from .capabilities import CapabilityError
    if len(raw) > MAX_RESPONSE_BYTES:
        raise CapabilityError("isolation_invalid_response", "Isolated step response is too large")
    try:
        response = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise CapabilityError("isolation_invalid_response", "Isolated step response is not JSON") from None
    if not isinstance(response, dict):
        raise CapabilityError("isolation_invalid_response", "Isolated step response must be an object")
    ok = response.get("ok")
    if type(ok) is not bool:
        raise CapabilityError("isolation_invalid_response", "Isolated step response has no status")
    if ok:
        unknown = set(response) - {"ok", "output", "used_bytes"}
        if unknown:
            raise CapabilityError("isolation_violation",
                                  "Isolated step response has unsupported control fields")
        output = response.get("output")
        used = response.get("used_bytes", 0)
        if not isinstance(output, dict) or type(used) is not int or used < 0 or used > max_bytes:
            raise CapabilityError("isolation_invalid_response", "Isolated step output is invalid")
        if set(output) & RESERVED_OUTPUT_KEYS:
            raise CapabilityError("isolation_violation",
                                  "Step output contains reserved control fields")
        return output, used
    unknown = set(response) - {"ok", "code", "message", "retryable"}
    if unknown:
        raise CapabilityError("isolation_violation",
                              "Isolated step response has unsupported control fields")
    code = response.get("code")
    message = response.get("message", "")
    retryable = response.get("retryable", False)
    if not isinstance(code, str) or not _ERR_CODE.fullmatch(code) or type(retryable) is not bool:
        raise CapabilityError("isolation_invalid_response", "Isolated step error is invalid")
    if not isinstance(message, str):
        message = ""
    raise CapabilityError(code, message[:300] or "Isolated step failed", retryable=retryable)


def run_step(iso: IsolationConfig, *, run_id: int, step: dict, goal_inputs: dict,
             step_outputs: dict, allowed_roots, max_bytes: int, allow_network: bool,
             publish_endpoints, timeout: float, web_endpoints=(), step_capabilities=None) -> tuple[dict, int]:
    """Execute one capability step in the isolated step role and validate its result."""
    from .capabilities import CapabilityError
    if not iso.enabled:
        raise CapabilityError("isolation_unavailable", "Isolation is not enabled")
    if not launcher_ready(iso.step_launcher) or not os.path.isdir(iso.step_home):
        raise CapabilityError("isolation_unavailable",
                              "Isolation step launcher or workspace is unavailable")
    request = {
        "step": step, "run_id": int(run_id), "step_home": iso.step_home,
        "allowed_roots": [str(path) for path in allowed_roots],
        "goal_inputs": goal_inputs, "step_outputs": step_outputs,
        "step_capabilities": step_capabilities or {},
        "max_bytes": int(max_bytes), "allow_network": bool(allow_network),
        "publish_endpoints": list(publish_endpoints),
        "web_endpoints": list(web_endpoints),
    }
    try:
        data = json.dumps(request, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        raise CapabilityError("invalid_input", "Step request is not serializable") from None
    if len(data) > MAX_REQUEST_BYTES:
        raise CapabilityError("invalid_input", "Step request is too large")
    try:
        result = _run_launcher(iso.step_launcher, data, timeout=timeout, cwd=iso.step_home)
    except subprocess.TimeoutExpired:
        raise CapabilityError("timeout", "Isolated step timed out") from None
    except OSError:
        raise CapabilityError("isolation_unavailable", "Isolated step launcher failed to start") from None
    if result.returncode != 0:
        raise CapabilityError("isolation_unavailable", "Isolated step launcher failed")
    return _parse_step_response(result.stdout, max_bytes)


@contextmanager
def model_scratch_dir(iso: IsolationConfig):
    """Create a scratch directory writable by the model role for one invocation."""
    from .errors import TaskFailure
    root = Path(iso.model_scratch)
    if not iso.enabled or not root.is_dir():
        raise TaskFailure("isolation_unavailable", "Isolation model scratch directory is missing.")
    name = "run-" + uuid.uuid4().hex
    directory = root / name
    try:
        os.mkdir(directory, mode=0o1733)
        directory.chmod(0o1733)
    except OSError:
        raise TaskFailure("isolation_unavailable", "Isolation model scratch directory is not writable.") from None
    try:
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False))
    sys.stdout.flush()


def cli_step_run() -> int:
    """Entry point executed inside the isolated step role."""
    from . import capabilities
    raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
    if len(raw) > MAX_REQUEST_BYTES:
        _emit({"ok": False, "code": "invalid_request", "message": "Request is too large"})
        return 0
    try:
        request = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        _emit({"ok": False, "code": "invalid_request", "message": "Request is not JSON"})
        return 0
    try:
        if not isinstance(request, dict):
            raise ValueError
        step = request["step"]
        ctx = capabilities.Context(
            home=Path(request["step_home"]), run_id=int(request["run_id"]),
            allowed_roots=[Path(item) for item in request["allowed_roots"]],
            goal_inputs=request.get("goal_inputs") or {}, max_bytes=int(request["max_bytes"]),
            model_call=None, allow_network=bool(request.get("allow_network")),
            publish_endpoints=tuple(request.get("publish_endpoints") or ()),
            web_endpoints=tuple(request.get("web_endpoints") or ()))
        ctx.step_outputs = request.get("step_outputs") or {}
        ctx.step_capabilities = request.get("step_capabilities") or {}
    except (KeyError, TypeError, ValueError):
        _emit({"ok": False, "code": "invalid_request", "message": "Request is invalid"})
        return 0
    try:
        output = capabilities.execute_step(ctx, step)
        payload = {"ok": True, "output": output, "used_bytes": int(ctx.used_bytes)}
    except capabilities.CapabilityError as exc:
        payload = {"ok": False, "code": exc.code, "message": str(exc)[:300],
                   "retryable": bool(exc.retryable)}
    except Exception:
        payload = {"ok": False, "code": "step_failed", "message": "Step execution failed"}
    _emit(payload)
    return 0
