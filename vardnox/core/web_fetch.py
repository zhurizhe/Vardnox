"""Controlled read-only HTTP(S) GET used by the web.fetch@1 delegation step.

Only explicitly approved origins (`[delegation] web_endpoints`) may use plain
HTTP, private addresses or non-443 ports. Every other target must be a public
HTTPS address on port 443 with no IP literal, credentials or private/metadata
host. Redirects are followed only after the same validation per hop.
"""

from datetime import datetime, timezone
import hashlib
import html
import http.client
import ipaddress
import re
import socket
import ssl
import time
from urllib.parse import urljoin, urlsplit, urlunsplit

from .capabilities import CapabilityError

MAX_URL = 2048
MAX_REDIRECTS = 3
MAX_RAW_BYTES = 512 * 1024
MAX_TEXT_CHARS = 100_000
TIMEOUT_SECONDS = 15
PRIVATE_SUFFIXES = (".local", ".internal", ".localhost", ".home.arpa")
_STRIP_BLOCKS = re.compile(r"(?is)<(script|style|noscript|template)\b[^>]*>.*?</\1\s*>")
_TITLE = re.compile(r"(?is)<title\b[^>]*>(.*?)</title\s*>")
_TAGS = re.compile(r"(?s)<[^>]+>")
_SPACE = re.compile(r"[ \t\r\f\v]+")
_LINK = re.compile(r"""(?is)<a\b[^>]*?\bhref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))[^>]*>(.*?)</a\s*>""")
MAX_LINKS = 100


def _is_public_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return addr.is_global and not (addr.is_private or addr.is_loopback or addr.is_link_local
                                   or addr.is_multicast or addr.is_reserved or addr.is_unspecified)


def _normalize_origin(scheme: str, host: str, port: int) -> str:
    default = 443 if scheme == "https" else 80
    shown = host if port == default else f"{host}:{port}"
    return f"{scheme}://{shown}"


def _validate(raw, allowlist: set[str]) -> str:
    if not isinstance(raw, str) or not raw or len(raw) > MAX_URL:
        raise CapabilityError("invalid_url", "URL is missing or too long")
    if any(ord(ch) <= 32 or ord(ch) >= 127 for ch in raw) or "\\" in raw:
        raise CapabilityError("invalid_url", "URL contains invalid characters")
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise CapabilityError("invalid_url", "Only http and https URLs are supported")
    if parts.username or parts.password:
        raise CapabilityError("invalid_url", "URL credentials are not allowed")
    host = (parts.hostname or "").lower()
    if not host:
        raise CapabilityError("invalid_url", "URL has no host")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError:
        raise CapabilityError("invalid_url", "URL port is invalid") from None
    origin = _normalize_origin(scheme, host, port)
    if origin not in allowlist:
        if scheme != "https":
            raise CapabilityError("https_required", "Only HTTPS is allowed for public targets")
        if port != 443:
            raise CapabilityError("port_not_allowed", "Only port 443 is allowed for public targets")
        if host == "localhost" or host.endswith(PRIVATE_SUFFIXES) or host in (
                "metadata", "metadata.google.internal"):
            raise CapabilityError("invalid_url", "Host is not a public target")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise CapabilityError("invalid_url", "IP literal targets are not allowed")
        try:
            infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except OSError:
            raise CapabilityError("network", "Host cannot be resolved", retryable=True) from None
        if not infos or any(not _is_public_ip(info[4][0]) for info in infos):
            raise CapabilityError("non_public_host", "Host resolves to a non-public address")
    path = parts.path or "/"
    return urlunsplit((scheme, parts.netloc.lower(), path, parts.query, ""))


def _request(url: str, timeout: float):
    parts = urlsplit(url)
    host = parts.hostname
    port = parts.port or (443 if parts.scheme == "https" else 80)
    target = (parts.path or "/") + (("?" + parts.query) if parts.query else "")
    if parts.scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=timeout,
                                           context=ssl.create_default_context())
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", target, headers={
            "User-Agent": "Vardnox-ReadOnly/1",
            "Accept": "text/html,application/json,text/plain,*/*",
            "Connection": "close",
        })
        response = conn.getresponse()
        headers = {key.lower(): value for key, value in response.getheaders()}
        raw = response.read(MAX_RAW_BYTES + 1)
        return response.status, headers, raw
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _decode(raw: bytes, charset: str | None) -> str:
    for encoding in (charset, "utf-8", "latin-1"):
        if not encoding:
            continue
        try:
            return raw.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def _html_text(markup: str):
    title = None
    found = _TITLE.search(markup)
    if found:
        title = html.unescape(_TAGS.sub("", found.group(1))).strip()[:300] or None
    cleaned = _STRIP_BLOCKS.sub(" ", markup)
    cleaned = _TAGS.sub(" ", cleaned)
    cleaned = html.unescape(cleaned)
    lines = []
    for line in cleaned.splitlines():
        line = _SPACE.sub(" ", line).strip()
        if line:
            lines.append(line)
    return title, "\n".join(lines)


def _extract_links(markup: str, base: str):
    links = []
    seen = set()
    for match in _LINK.finditer(markup):
        href = (match.group(1) or match.group(2) or match.group(3) or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "data:")):
            continue
        url = urljoin(base, href)
        if urlsplit(url).scheme not in ("http", "https"):
            continue
        label = html.unescape(_TAGS.sub("", match.group(4))).strip()
        label = _SPACE.sub(" ", label)[:120]
        key = (url, label)
        if key in seen:
            continue
        seen.add(key)
        links.append({"url": url, "text": label})
        if len(links) >= MAX_LINKS:
            break
    return links


def fetch(ctx, args: dict) -> dict:
    if not getattr(ctx, "allow_network", False):
        raise CapabilityError("network_not_allowed", "Read-only delegation network is not enabled")
    allowlist = {str(item).rstrip("/").lower() for item in getattr(ctx, "web_endpoints", ())}
    current = _validate(args["url"], allowlist)
    started = time.monotonic()
    deadline = started + TIMEOUT_SECONDS
    redirects = []
    for _ in range(MAX_REDIRECTS + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CapabilityError("timeout", "Web fetch timed out")
        try:
            status, headers, raw = _request(current, remaining)
        except ssl.SSLCertVerificationError:
            raise CapabilityError("tls_certificate", "Web certificate verification failed") from None
        except TimeoutError:
            raise CapabilityError("timeout", "Web fetch timed out", retryable=True) from None
        except ssl.SSLError:
            raise CapabilityError("tls", "Web TLS connection failed", retryable=True) from None
        except (OSError, http.client.HTTPException):
            raise CapabilityError("network", "Web request failed", retryable=True) from None
        location = headers.get("location")
        if status in (301, 302, 303, 307, 308) and location:
            next_url = urljoin(current, location)
            try:
                next_url = _validate(next_url, allowlist)
            except CapabilityError:
                raise CapabilityError("redirect_blocked", "Redirect target is not allowed") from None
            if next_url == current or len(redirects) >= MAX_REDIRECTS:
                raise CapabilityError("redirect_blocked", "Too many redirects")
            redirects.append({"from": current, "to": next_url, "status": status})
            current = next_url
            continue
        break
    ctype = headers.get("content-type", "").split(";")[0].strip().lower() or "text/plain"
    if not (ctype.startswith("text/") or ctype in ("application/json", "application/xml",
                                                   "application/xhtml+xml")
            or ctype.endswith("+json") or ctype.endswith("+xml")):
        raise CapabilityError("unsupported_content", "Response is not textual content")
    raw_truncated = len(raw) > MAX_RAW_BYTES
    raw = raw[:MAX_RAW_BYTES]
    ctx.charge_bytes(len(raw))
    charset = None
    for part in headers.get("content-type", "").split(";")[1:]:
        part = part.strip()
        if part.lower().startswith("charset="):
            charset = part.split("=", 1)[1].strip().strip('"').strip("'")
    body = _decode(raw, charset)
    title = None
    links = []
    login_wall = False
    if ctype in ("text/html", "application/xhtml+xml"):
        raw_html = body
        links = _extract_links(raw_html, current)
        title, body = _html_text(raw_html)
        try:
            from .browser_reader import _is_login_wall
            login_wall = _is_login_wall(title or "", body)
        except Exception:
            login_wall = False
    truncated = raw_truncated or len(body) > MAX_TEXT_CHARS
    text = body[:MAX_TEXT_CHARS]
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "url": current, "source_ref": current, "status": status, "content_type": ctype,
        "title": title, "text": text, "truncated": truncated, "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(), "fetched_at": now, "observed_at": now,
        "redirects": redirects, "links": links, "login_wall": login_wall,
        "duration_ms": int((time.monotonic() - started) * 1000),
    }
