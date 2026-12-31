"""Browser-rendered single page read for the web.browse@1 delegation step.

Uses the existing controlled public-web browser session (Playwright MCP +
Chromium through the configured `[browser]` launcher) so JavaScript-rendered
content is captured, while keeping the same URL validation, login-wall stop,
size limits and read-only behaviour as the Slack public-web path.
"""

from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import time
import uuid

from .capabilities import CapabilityError
from . import web_fetch

SESSION_TIMEOUT = 45


def _validator(allowlist: set[str]):
    def validate(raw: str) -> str:
        try:
            return web_fetch._validate(raw, allowlist)
        except CapabilityError as exc:
            raise ValueError(exc.code) from None
    return validate


class _TempDir:
    def __init__(self, home: Path):
        self.root = home / "runtime" / "browse-runs"
        self.path = None

    def __enter__(self) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / ("run-" + uuid.uuid4().hex)
        os.mkdir(path, 0o700)
        self.path = path
        return path

    def __exit__(self, *exc):
        if self.path is not None:
            shutil.rmtree(self.path, ignore_errors=True)


def _directory(ctx):
    if getattr(ctx, "lock_fd", None) is not None:
        from ._task_files import task_directory
        return task_directory(ctx.home, ctx.lock_fd, isolated=True)
    return _TempDir(ctx.home)


def browse(ctx, args: dict) -> dict:
    if not getattr(ctx, "allow_network", False):
        raise CapabilityError("network_not_allowed", "Read-only delegation network is not enabled")
    config = getattr(ctx, "browser", None)
    if config is None or not getattr(config, "enabled", False) or not getattr(config, "command", None):
        raise CapabilityError("browser_unavailable",
                              "Controlled browser is not configured for delegation")
    allowlist = {str(item).rstrip("/").lower() for item in getattr(ctx, "web_endpoints", ())}
    url = web_fetch._validate(args["url"], allowlist)
    started = time.monotonic()
    from .web_reader import WebSession, ReaderUnavailable, ReaderRuntimeError
    session = WebSession({"query": "", "seed_url": url, "progress": {}}, config,
                         timeout=SESSION_TIMEOUT, url_validator=_validator(allowlist))
    with _directory(ctx) as directory:
        try:
            session.attach(Path(directory))
            reply = session._open_page(url, "")
        except (ReaderUnavailable, ReaderRuntimeError) as exc:
            raise CapabilityError(exc.code, "Browser page read failed") from None
        finally:
            session.close()
    if not reply.get("ok"):
        code = reply.get("error") or "browser_unavailable"
        messages = {
            "limit_reached": "Page budget reached",
            "login_required": "Login wall encountered; path stopped",
            "access_denied": "Page access was denied",
            "not_found": "Page was not found",
            "empty_content": "Page returned no readable content",
            "unsupported_redirect": "Redirect target is not allowed",
            "navigation_error": "Browser navigation failed",
        }
        raise CapabilityError(code, messages.get(code, "Browser page read failed"))
    content = reply.get("content") or ""
    data = content.encode("utf-8")
    ctx.charge_bytes(len(data))
    now = reply.get("read_at") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "url": reply.get("url") or url, "source_ref": reply.get("url") or url,
        "status": 200, "title": reply.get("title") or "", "text": content,
        "truncated": bool(reply.get("truncated")), "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(), "fetched_at": now, "observed_at": now,
        "rendered": True, "links": reply.get("links", [])[:40],
        "duration_ms": int((time.monotonic() - started) * 1000),
    }
