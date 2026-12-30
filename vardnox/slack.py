"""Optional single-owner Slack DM and explicit-channel mention bridge."""

import fcntl
import json
import logging
import re
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from .core.browser import PageUrlError, normalize_page_url
from .core.governance import read_config
from .core.state import State

_BROWSER_COMMAND = re.compile(r"^浏览(?:\s+|$)")
_SLACK_LINK_START = re.compile(r"<[^<>]*>")
_SLACK_ESCAPES = (("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&"))

# Fixed, safe notices for cancelled browsing requests. Codes never contain
# user text, URLs or diagnostics.
BROWSER_NOTICES = {
    "invalid_url": "浏览请求无效：请提供单个、无查询参数和片段的 HTTPS 页面地址。",
    "https_required": "浏览请求无效：仅支持 HTTPS 页面。",
    "query_not_allowed": "浏览请求无效：试用期仅支持不带查询参数（?…）的页面地址。",
    "fragment_not_allowed": "浏览请求无效：试用期仅支持不带片段（#…）的页面地址。",
    "port_not_allowed": "浏览请求无效：仅支持标准 HTTPS 端口。",
    "credentials_not_allowed": "浏览请求无效：地址不能包含凭据。",
    "multiple_links": "浏览请求无效：一次只能指定一个网页地址。",
    "origin_not_allowed": "该网页来源未获批准，未执行浏览。",
    "channel_use_dm": "浏览请求请改用私信发送，频道中不返回网页正文。",
    "authorization_changed": "该浏览请求的授权已变化，已取消，未访问网页。",
    "browser_unavailable": "浏览器预检失败，未执行浏览；请运营者修复后重新提交。",
    "browser_busy": "浏览器正忙，未执行浏览；请稍后重新提交。",
    # Page-level failures; wording mirrors generic browser failure categories.
    "page_unreachable": "页面无法连接，未读到内容，请稍后重试或换一个已批准的地址。",
    "access_denied": "站点拒绝访问该页面，未读到内容。",
    "not_found": "该页面不存在，未读到内容。",
    "login_required": "该页面需要登录后查看，本次不开放登录，未读到内容。",
    "empty_content": "页面没有可读正文，未读到内容。",
    "navigation_timeout": "页面加载超时，未读到内容。",
    "navigation_error": "浏览器加载页面失败，未读到内容。",
    "unsupported_redirect": "页面跳转到了未批准的来源，已停止读取。",
    "invalid_page": "页面内容无法安全读取，已停止。",
}


def browser_notice(code: str) -> str:
    """User-facing text for a fixed code; never echoes user input."""
    return BROWSER_NOTICES.get(code, BROWSER_NOTICES["browser_unavailable"])


@dataclass(frozen=True)
class SlackConfig:
    app_id: str
    team_id: str
    user_id: str
    channel_ids: tuple[str, ...] = ()
    channel_results: bool = False


def _decode_slack_entities(text: str) -> str:
    """Decode Slack's three text escapes once, in the documented order."""
    for entity, char in _SLACK_ESCAPES:
        text = text.replace(entity, char)
    return text


def _link_targets(text: str) -> list[str] | None:
    """Return real targets of Slack link tokens, or None if malformed."""
    targets = []
    for match in _SLACK_LINK_START.finditer(text):
        token = match.group(0)[1:-1]
        if "|" in token:
            target, label = token.split("|", 1)
            if not label:
                return None
        else:
            target = token
        if not target:
            return None
        targets.append(target)
    return targets


def parse_browser_request(text: str) -> tuple[bool, str | None, str]:
    """Parse a new Slack message.

    Returns ``(is_browser_request, url_or_None, error_code_or_"")``. A request
    is recognised only when the first word is exactly ``浏览``. The address
    must be one unambiguous, unescaped HTTPS page URL: Slack-wrapped form
    ``<https://…>`` or ``<https://…|label>`` is accepted; the label is never
    used. Query strings, fragments and credentials are rejected in this first
    version. Raw Slack entities in the URL mean the target was encoded, which
    would change its meaning, so it is rejected as ambiguous.
    """
    if not _BROWSER_COMMAND.match(text):
        return False, None, ""
    parts = text.split(None, 1)
    rest = parts[1] if len(parts) > 1 else ""
    if not rest.strip():
        return True, None, "invalid_url"
    targets = _link_targets(rest)
    if targets is None:
        return True, None, "invalid_url"
    plain = _SLACK_LINK_START.sub(" ", rest).split()
    if len(targets) > 1:
        return True, None, "multiple_links"
    if targets:
        # Wrapped form: the link token must be the only address-like item.
        if plain and any("://" in token or token.lower().startswith("www.") for token in plain):
            return True, None, "multiple_links"
        raw = targets[0]
    else:
        raw = plain[0]
        # A link whose display label differs from its target is fine only in
        # wrapped form; any other URL-looking token makes the request ambiguous.
        if any("://" in token or token.lower().startswith("www.") for token in plain[1:]):
            return True, None, "multiple_links"
        if len(plain) > 1 and "://" not in raw:
            return True, None, "invalid_url"
    raw = _decode_slack_entities(raw)
    if not raw or "://" not in raw:
        return True, None, "invalid_url"
    try:
        canonical, _ = normalize_page_url(raw)
    except PageUrlError as exc:
        return True, None, exc.code
    return True, canonical, ""


def _public_web_url(raw: str) -> str | None:
    """Basic ingress check for a public-web URL (DNS/public-address checks happen in worker)."""
    from urllib.parse import urlsplit, urlunsplit
    if not isinstance(raw, str) or not raw or len(raw) > 2048:
        return None
    if any(ord(ch) <= 32 or ord(ch) >= 127 for ch in raw) or "\\" in raw:
        return None
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    if (parts.scheme.lower() != "https" or not host or parts.username or parts.password
            or parts.port not in (None, 443) or "." not in host or host == "localhost"
            or host.endswith((".local", ".internal", ".localhost", ".home", ".lan"))
            or host in ("metadata", "metadata.google.internal")):
        return None
    try:
        import ipaddress
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    return urlunsplit(("https", host, parts.path or "/", parts.query, ""))


def parse_public_web_request(text: str):
    """Return (is_web_request, query, seed_url, error_code) for public_web mode.

    Explicit natural-language search/verify/compare requests trigger without a
    URL. A bare pasted link or ordinary chat never grants web access.
    """
    if _BROWSER_COMMAND.match(text):
        parts = text.split(None, 1)
        rest = parts[1] if len(parts) > 1 else ""
        if not rest.strip():
            return True, text.strip(), None, "invalid_url"
        targets = _link_targets(rest)
        if targets is None:
            return True, text.strip(), None, "invalid_url"
        plain = _SLACK_LINK_START.sub(" ", rest).split()
        urls = [token for token in plain if "://" in token or token.lower().startswith("www.")]
        if len(targets) > 1 or (targets and urls) or (not targets and len(urls) > 1):
            return True, text.strip(), None, "multiple_links"
        raw = targets[0] if targets else (plain[0] if plain else "")
        raw = _decode_slack_entities(raw)
        if not raw or "://" not in raw:
            return True, text.strip(), None, "invalid_url"
        canonical = _public_web_url(raw)
        if canonical is None:
            return True, text.strip(), None, "invalid_url"
        return True, text.strip(), canonical, ""
    if _web_intent(text):
        stripped = _SLACK_LINK_START.sub(" ", text)
        tokens = [t for t in stripped.split() if "://" not in t and not t.lower().startswith("www.")]
        if not tokens and _SLACK_LINK_START.search(text):
            return False, "", None, ""  # bare pasted link only
        query = text.strip()
        if not query or len(query) > 500:
            return True, "", None, "invalid_url"
        return True, query, None, ""
    return False, "", None, ""


def _matches(value, pattern: str) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def load_slack_config(config: dict) -> SlackConfig | None:
    spec = config.get("slack", {})
    if not isinstance(spec, dict) or spec.keys() - {
        "enabled", "app_id", "team_id", "user_id", "channel_ids", "channel_results"
    }:
        raise ValueError("Unexpected [slack] config key")
    enabled = spec.get("enabled", False)
    if type(enabled) is not bool:
        raise ValueError("slack.enabled must be a boolean")
    if not enabled:
        return None
    for field, prefix in (("app_id", "A"), ("team_id", "T"), ("user_id", "[UW]")):
        if not _matches(spec.get(field), prefix + "[A-Z0-9]+"):
            raise ValueError(f"Set slack.{field} to a single Slack ID")
    channels = spec.get("channel_ids", [])
    results = spec.get("channel_results", False)
    if (not isinstance(channels, list) or any(not _matches(c, "[CG][A-Z0-9]+") for c in channels)
            or len(channels) != len(set(channels))):
        raise ValueError("slack.channel_ids must be a list of unique Slack channel IDs")
    if type(results) is not bool or (results and not channels):
        raise ValueError("slack.channel_results requires a boolean and an explicit channel allowlist")
    return SlackConfig(spec["app_id"], spec["team_id"], spec["user_id"], tuple(channels), results)


def _incoming_message(payload: dict, config: SlackConfig, bot_user_id: str | None = None) -> dict | None:
    if (not isinstance(payload, dict) or payload.get("type") != "event_callback"
            or payload.get("api_app_id") != config.app_id or payload.get("team_id") != config.team_id
            or payload.get("is_ext_shared_channel") or not _matches(payload.get("event_id"), "Ev[A-Za-z0-9]+")):
        return None
    event = payload.get("event")
    if (not isinstance(event, dict) or event.get("user") != config.user_id
            or event.get("subtype") is not None or event.get("bot_id") or event.get("bot_profile")
            or event.get("hidden") or event.get("files") or event.get("edited")
            or not isinstance(event.get("text"), str) or not event["text"].strip()):
        return None
    if not _matches(event.get("ts"), r"[0-9]+\.[0-9]+"):
        return None
    if "thread_ts" in event and not _matches(event["thread_ts"], r"[0-9]+\.[0-9]+"):
        return None
    if event.get("type") == "message" and event.get("channel_type") == "im" and _matches(event.get("channel"), "D[A-Z0-9]+"):
        return event
    if (event.get("type") != "app_mention" or event.get("channel") not in config.channel_ids
            or event.get("channel_type") not in (None, "channel", "group")
            or not _matches(bot_user_id, "[UW][A-Z0-9]+")):
        return None
    mention = f"<@{bot_user_id}>"
    if mention not in event["text"]:
        return None
    text = event["text"].replace(mention, "").strip()
    if not text:
        return None
    return {**event, "text": text}


def _prepare(state: State) -> None:
    # Optional tables share the queue transaction, without changing non-Slack homes.
    state.db.execute("""
        CREATE TABLE IF NOT EXISTS slack_messages (
            task_id INTEGER PRIMARY KEY REFERENCES tasks(id), event_id TEXT UNIQUE NOT NULL,
            app_id TEXT NOT NULL, team_id TEXT NOT NULL, user_id TEXT NOT NULL, bot_id TEXT NOT NULL,
            channel TEXT NOT NULL, thread_ts TEXT NOT NULL, delivery TEXT NOT NULL DEFAULT 'pending'
        )
    """)
    state.db.execute("""
        CREATE TABLE IF NOT EXISTS browser_tasks (
            task_id INTEGER PRIMARY KEY REFERENCES tasks(id),
            browser_url TEXT, browser_outcome TEXT, browser_reason TEXT, read_at TEXT,
            final_url TEXT, title TEXT, truncated INTEGER, http_status INTEGER
        )
    """)
    state.db.execute("""
        CREATE TABLE IF NOT EXISTS slack_controls (
            event_id TEXT PRIMARY KEY, action TEXT NOT NULL, task_id INTEGER, created REAL NOT NULL
        )
    """)
    # Older Slack homes predate browser routing and conversation metadata.
    # Adding nullable columns is idempotent and never grants browsing to old tasks.
    columns = {row["name"] for row in state.db.execute("PRAGMA table_info(slack_messages)")}
    for name, declaration in (
            ("browser_url", "TEXT"), ("browser_outcome", "TEXT"), ("browser_reason", "TEXT"),
            ("event_ts", "TEXT"), ("conv_key", "TEXT"), ("branch_id", "TEXT"),
            ("parent_conv_key", "TEXT"), ("parent_branch_id", "TEXT"), ("root_ts", "TEXT"),
            ("kind", "TEXT DEFAULT 'chat'")):
        if name not in columns:
            state.db.execute(f"ALTER TABLE slack_messages ADD COLUMN {name} {declaration}")
    branch_columns = {row["name"] for row in state.db.execute("PRAGMA table_info(conversation_branches)")}
    if branch_columns and "fresh" not in branch_columns:
        state.db.execute("ALTER TABLE conversation_branches ADD COLUMN fresh INTEGER NOT NULL DEFAULT 0")
    browser_columns = {row["name"] for row in state.db.execute("PRAGMA table_info(browser_tasks)")}
    for name, declaration in (("web_mode", "TEXT"), ("web_query", "TEXT"),
                              ("sources", "TEXT"), ("progress", "TEXT")):
        if name not in browser_columns:
            state.db.execute(f"ALTER TABLE browser_tasks ADD COLUMN {name} {declaration}")
    # Only called under the bridge lock. A previous sender died mid-request.
    state.db.execute("UPDATE slack_messages SET delivery='unconfirmed' WHERE delivery='sending'")


def browser_binding(state: State, task_id: int, config: dict):
    """Re-exported for tests and the worker: see State.browser_binding."""
    return state.browser_binding(task_id, config)


def _browser_notice_row(row) -> str | None:
    """Fixed notice for cancelled browsing tasks, from their recorded code only."""
    outcome = row["browser_outcome"]
    if outcome == "denied":
        code = row["browser_reason"] or "authorization_changed"
        return browser_notice(code)
    if outcome == "unavailable":
        return browser_notice(row["browser_reason"] or "browser_unavailable")
    return None


def _row_get(row, key, default=None):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _response_field(response, key):
    """Read one field from a Slack response (plain dict or SlackResponse)."""
    if response is None:
        return None
    getter = getattr(response, "get", None)
    if callable(getter):
        try:
            return getter(key)
        except Exception:
            return None
    return response.get(key) if isinstance(response, dict) else getattr(response, key, None)


def _reply(row, channel_results: bool = False) -> str:
    prefix = f"Task #{row['task_id']} · {row['status']}"
    if row["status"] == "cancelled":
        notice = _browser_notice_row(row)
        if notice:
            # Channel browsing requests never get page text; only this notice.
            return prefix + "\n" + notice
        return prefix  # Ordinary cancellations stay terse.
    if row["status"] != "succeeded":
        return prefix  # Never expose error details, command output or context.
    if not row["channel"].startswith("D") and not channel_results:
        return prefix + " · result retained locally"
    sources = _row_get(row, "sources")
    if row["browser_outcome"] == "read" and sources:
        try:
            items = json.loads(sources) if isinstance(sources, str) else sources
        except ValueError:
            items = []
        lines = []
        for index, item in enumerate(items[:8], 1):
            if not isinstance(item, dict) or not item.get("url"):
                continue
            lines.append(f"\n来源 {index}：{item['url']} ｜ {item.get('title') or '（无标题）'}"
                         f" ｜ 读取于 {item.get('read_at') or ''} UTC")
        if lines:
            body = prefix + "".join(lines) + "\n" + (row["result"] or "")
            suffix = f"\n… Full reply: vardnox status {row['task_id']}"
            if len(body) + len(suffix) > 4000:
                body = body[:4000 - len(suffix)] + suffix
            return body
    if row["browser_outcome"] == "read" and row["final_url"]:
        # Source, title and reading time come from the worker's record, never
        # from the model's reply, so a fabricated answer cannot pass. These
        # fields stay ahead of the model text when the reply is truncated.
        title = row["title"] or "（无标题）"
        provenance = (f"\n来源 {row['final_url']} ｜ {title} ｜ 读取于 "
                      f"{row['read_at'] or ''} UTC")
        body = prefix + provenance + "\n" + (row["result"] or "")
        suffix = f"\n… Full reply: vardnox status {row['task_id']}"
        if len(body) + len(suffix) > 4000:
            body = body[:4000 - len(suffix)] + suffix
        return body
    text = prefix + "\n" + row["result"]
    if len(text) > 4000:
        suffix = f"\n… Full reply: vardnox status {row['task_id']}"
        return text[:4000 - len(suffix)] + suffix
    return text


_RESET_COMMAND = "新对话"
_APPROVAL_COMMAND = re.compile(r"^\s*(允许|拒绝)\s*#([0-9]{1,18})\s*$")
# Natural-language web intent. A quoted mention ("把‘请搜索’翻译成英文") or a
# negated instruction ("不要联网") is never a request; "比较好" is an adverb,
# not a comparison; and a bare follow-up like "刚才第二个网站叫什么？" stays chat.
_QUOTED = re.compile(r"[‘’“”\"'「」『』][^‘’“”\"'「」『』]{0,120}[‘’“”\"'「」『』]")
_NEGATED_WEB = re.compile(
    r"(不要|别|不用|不需要|无需|禁止|不准|不能|勿)\s*"
    r"(联网|上网|搜索|搜一下|搜一搜|查一下|查证|查找|检索|对比|比较|"
    r"访问|打开|浏览|查看|点开|点击)(网页|网站|页面|站点|网址|链接)?")
_STRONG_WEB = re.compile(r"(搜索|搜一下|搜一搜|查一下|查证|联网|上网|查找|检索|对比)")
_COMPARE_WEB = re.compile(r"比较(?=[\sA-Za-z0-9，。？！、:：;；‘’“”\"'（(]|一下|下|这|那|其|两个|两种|各)")
_ACTION_WEB = re.compile(r"(只看|查看|打开|访问|浏览|排序|筛选|翻页|刷新|最新一条|按时间)")
_SITE_NOUN = re.compile(r"(网站|网页|页面|站点|网址|链接)")


def _web_intent(text: str) -> bool:
    cleaned = _QUOTED.sub(" ", text or "")
    # Remove explicit negated web instructions before looking for an intent;
    # "请原样回复…不要访问网页" must stay ordinary chat, while a later real
    # action ("不要比较，只看第二个网站") can still trigger web access.
    cleaned = _NEGATED_WEB.sub(" ", cleaned)
    if _STRONG_WEB.search(cleaned) or _COMPARE_WEB.search(cleaned):
        return True
    return bool(_ACTION_WEB.search(cleaned) and _SITE_NOUN.search(cleaned))


def _conversation_keys(state: State, binding, event: dict, direct: bool):
    """Return (conv_key, parent_conv_key, parent_branch_id, root_ts) for one message."""
    app_id, team_id, user_id, bot_id = binding
    channel = event["channel"]
    ts = event["ts"]
    thread = event.get("thread_ts")
    scope = f"{app_id}:{team_id}:{user_id}:{bot_id}"
    if direct:
        if thread and thread != ts:
            conv_key = f"dm:{scope}:{channel}:thread:{thread}"
            parent_key = f"dm:{scope}:{channel}:main"
            root = state.db.execute("""SELECT branch_id FROM slack_messages
                WHERE channel=? AND event_ts=? AND app_id=? AND team_id=? AND user_id=? AND bot_id=?
                ORDER BY task_id LIMIT 1""", (channel, thread, app_id, team_id, user_id, bot_id)).fetchone()
            return conv_key, parent_key, (root["branch_id"] if root else None), thread
        return f"dm:{scope}:{channel}:main", None, None, None
    root = thread or ts
    return f"channel:{scope}:{channel}:thread:{root}", None, None, root


def _current_branch(state: State, conv_key: str, now: float) -> tuple[str, bool]:
    row = state.db.execute("SELECT branch_id,fresh FROM conversation_branches WHERE conv_key=?",
                           (conv_key,)).fetchone()
    if row is not None:
        return row["branch_id"], bool(row["fresh"])
    state.db.execute("""INSERT INTO conversation_branches(conv_key,branch_id,updated,fresh)
        VALUES(?,?,?,0)""", (conv_key, "1", now))
    return "1", False


def _reset_branch(state: State, conv_key: str, now: float) -> str:
    row = state.db.execute("SELECT branch_id FROM conversation_branches WHERE conv_key=?",
                           (conv_key,)).fetchone()
    current = row["branch_id"] if row else "0"
    try:
        new_branch = str(int(current) + 1)
    except ValueError:
        new_branch = f"{current}.1"
    state.db.execute("""INSERT INTO conversation_branches(conv_key,branch_id,updated,fresh) VALUES(?,?,?,1)
        ON CONFLICT(conv_key) DO UPDATE SET branch_id=excluded.branch_id,updated=excluded.updated,fresh=1""",
                     (conv_key, new_branch, now))
    return new_branch


def _insert_message(state: State, event_id: str, binding, event: dict, *, task_id: int,
                    conv: tuple, kind: str = "chat", thread_ts: str | None = None,
                    browser_url=None, browser_outcome=None, browser_reason=None) -> None:
    conv_key, branch_id, parent_key, parent_branch, root_ts, event_ts = conv
    state.db.execute("""INSERT INTO slack_messages
        (task_id,event_id,app_id,team_id,user_id,bot_id,channel,thread_ts,
         browser_url,browser_outcome,browser_reason,event_ts,conv_key,branch_id,
         parent_conv_key,parent_branch_id,root_ts,kind)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (task_id, event_id, *binding, event["channel"], thread_ts or event.get("thread_ts", event["ts"]),
         browser_url, browser_outcome, browser_reason, event_ts, conv_key, branch_id,
         parent_key, parent_branch, root_ts, kind))
    state.db.execute("UPDATE tasks SET conv_key=? WHERE id=?", (conv_key, task_id))


class Bridge:
    def __init__(self, home: Path, config: SlackConfig, bot_id: str, bot_user_id: str | None = None):
        self.home = home
        self.config = config
        self.bot_user_id = bot_user_id
        self.binding = (config.app_id, config.team_id, config.user_id, bot_id)

    def check_binding(self) -> None:
        if load_slack_config(read_config(self.home)) != self.config:
            raise RuntimeError("Slack configuration changed. Restart the bridge.")

    def receive(self, client, request) -> None:
        """SDK listener thread. Never share the main thread's SQLite connection."""
        event = _incoming_message(request.payload, self.config, self.bot_user_id) if request.type == "events_api" else None
        if event is not None:
            try:
                state = State(self.home)
                with closing(state.db):
                    state.db.execute("PRAGMA busy_timeout=1000")
                    with state.write_transaction():
                        self.check_binding()
                        event_id = request.payload["event_id"]
                        if not state.db.execute("SELECT 1 FROM slack_messages WHERE event_id=?",
                                                (event_id,)).fetchone():
                            self._route(state, event_id, event)
            except Exception:
                # No ACK before commit. Slack may redeliver this event.
                print("Slack: could not persist message; check configuration and local storage.", file=sys.stderr)
                return
        try:
            client.send_socket_mode_response({"envelope_id": request.envelope_id})
        except Exception:
            print("Slack: event acknowledgement failed.", file=sys.stderr)

    def _handle_approval(self, state: State, event_id: str, event: dict, match, now: float) -> None:
        """Consume an exact approval command only in the matching DM approval thread."""
        if state.db.execute("SELECT 1 FROM slack_controls WHERE event_id=?", (event_id,)).fetchone():
            return
        action = "approved" if match.group(1) == "允许" else "denied"
        task_id = int(match.group(2))
        approval = state.db.execute("""SELECT * FROM approvals WHERE task_id=?
            ORDER BY id DESC LIMIT 1""", (task_id,)).fetchone()
        valid = (
            approval is not None and approval["status"] == "pending"
            and approval["app_id"] == self.binding[0] and approval["team_id"] == self.binding[1]
            and approval["user_id"] == self.binding[2] and approval["bot_id"] == self.binding[3]
            and event.get("channel") == approval["message_channel"]
            and approval["message_ts"] is not None
            and event.get("thread_ts") == approval["message_ts"]
        )
        if not valid:
            # Wrong person/thread/channel, stale request or forged text: never authorize.
            state.db.execute("""INSERT OR IGNORE INTO slack_controls(event_id,action,task_id,created)
                VALUES (?,?,?,?)""", (event_id, "ignored", task_id, now))
            return
        if now >= approval["expires_at"]:
            state.db.execute("UPDATE approvals SET status='expired', decided_at=? WHERE id=?",
                             (now, approval["id"]))
            state.finish(task_id, "cancelled", error="Paid approval expired.",
                         error_code="approval_expired")
        else:
            state.decide_approval(approval["id"], action, now)
        state.db.execute("""INSERT OR IGNORE INTO slack_controls(event_id,action,task_id,created)
            VALUES (?,?,?,?)""", (event_id, action, task_id, now))

    def _route(self, state: State, event_id: str, event: dict) -> None:
        """Queue one task and its routing row inside the caller's transaction.

        Parsing happens in the same transaction that stores the task, so a
        rejected request never leaves the original text, URL or credentials in
        the database, policy events or replies.
        """
        from .core.browser import load_browser_config, normalize_origin

        channel = event["channel"]
        direct = channel.startswith("D")
        now = time.time()
        text = event["text"]

        match = _APPROVAL_COMMAND.match(text)
        if match and direct:
            self._handle_approval(state, event_id, event, match, now)
            return

        conv_key, parent_key, parent_branch, root_ts = _conversation_keys(
            state, self.binding, event, direct)
        if text.strip() == _RESET_COMMAND:
            branch = _reset_branch(state, conv_key, now)
            conv = (conv_key, branch, None, None, root_ts, event["ts"])
            task_id = state.enqueue(_RESET_COMMAND, now)
            state.db.execute("UPDATE tasks SET status='succeeded', finished=?, result=? WHERE id=?",
                             (now, "已开始新对话。", task_id))
            _insert_message(state, event_id, self.binding, event, task_id=task_id,
                            conv=conv, kind="control")
            return
        branch, fresh = _current_branch(state, conv_key, now)
        if fresh:
            # A branch created by "新对话" starts clean and does not inherit
            # the root or thread turns of earlier branches.
            parent_key = parent_branch = None
        conv = (conv_key, branch, parent_key, parent_branch, root_ts, event["ts"])

        config = read_config(self.home)
        browser_spec = config.get("browser") if isinstance(config, dict) else None
        raw_allowed = []
        if isinstance(browser_spec, dict) and isinstance(browser_spec.get("allowed_origins"), list):
            for item in browser_spec["allowed_origins"]:
                try:
                    raw_allowed.append(normalize_origin(item))
                except PageUrlError:
                    pass
        try:
            browser = load_browser_config(config)
            mode = browser.mode if browser.enabled else None
            restricted = browser.enabled and browser.mode in ("slack_dm", "public_web")
            allowed = browser.allowed_origins
            config_invalid = False
        except ValueError:
            mode = None
            # A broken [browser] config must never turn a browsing request into
            # ordinary chat. Keep the raw allowlist only to produce the same
            # fixed rejection categories; nothing is authorised while invalid.
            # An explicitly disabled valid config keeps old chat semantics.
            restricted = False
            allowed = tuple(raw_allowed)
            config_invalid = True
        if not restricted and not config_invalid:
            # Browsing disabled: every message stays ordinary chat. The
            # message text is never reinterpreted later as an authorisation.
            task_id = state.enqueue(text, now)
            _insert_message(state, event_id, self.binding, event, task_id=task_id, conv=conv)
            return
        if mode == "public_web":
            is_web, query, seed_url, code = parse_public_web_request(text)
            if not is_web:
                task_id = state.enqueue(text, now)
                _insert_message(state, event_id, self.binding, event, task_id=task_id, conv=conv)
                return
            if not direct:
                code = "channel_use_dm"
            if code:
                task_id = state.enqueue(f"[浏览请求未执行：{code}]", now)
                _insert_message(state, event_id, self.binding, event, task_id=task_id, conv=conv,
                                kind="browser", browser_outcome="denied", browser_reason=code)
                state.cancel(task_id)
                return
            task_id = state.enqueue(text, now)
            state.db.execute("UPDATE tasks SET data_class='public' WHERE id=?", (task_id,))
            _insert_message(state, event_id, self.binding, event, task_id=task_id, conv=conv,
                            kind="browser", browser_url=seed_url)
            state.db.execute("""INSERT INTO browser_tasks(task_id, browser_url, web_mode, web_query)
                VALUES (?, ?, 'public_web', ?)""", (task_id, seed_url, query))
            return
        if config_invalid and _web_intent(text) and not _BROWSER_COMMAND.match(text):
            # A broken [browser] config must not silently turn an explicit
            # public-web request into ordinary chat.
            code = "browser_unavailable"
            task_id = state.enqueue(f"[浏览请求未执行：{code}]", now)
            _insert_message(state, event_id, self.binding, event, task_id=task_id, conv=conv,
                            kind="browser", browser_outcome="denied", browser_reason=code)
            state.cancel(task_id)
            return
        is_browser, url, code = parse_browser_request(text)
        if not is_browser:
            task_id = state.enqueue(text, now)
            _insert_message(state, event_id, self.binding, event, task_id=task_id, conv=conv)
            return
        if not direct:
            code = "channel_use_dm"
        elif code == "" and url is not None:
            if normalize_origin("/".join(url.split("/", 3)[:3])) not in allowed:
                code = "origin_not_allowed"
        elif code == "":
            code = "invalid_url"
        if code == "" and config_invalid:
            # Configuration is broken but not clearly disabled: never execute
            # or fall back to chat; cancel with a fixed notice and zero charge.
            code = "browser_unavailable"
        if code:
            # Sanitised cancelled task: the raw request is never stored as task text.
            task_id = state.enqueue(f"[浏览请求未执行：{code}]", now)
            _insert_message(state, event_id, self.binding, event, task_id=task_id, conv=conv,
                            kind="browser", browser_outcome="denied", browser_reason=code)
            state.cancel(task_id)
            return
        task_id = state.enqueue(text, now)
        _insert_message(state, event_id, self.binding, event, task_id=task_id, conv=conv,
                        kind="browser", browser_url=url)
        state.db.execute("INSERT INTO browser_tasks(task_id, browser_url) VALUES (?, ?)",
                         (task_id, url))

    def _deliver_approval(self, state: State, web) -> float | None:
        """Send one pending paid-fallback approval prompt to the authorised user."""
        row = state.db.execute("""SELECT * FROM approvals WHERE status='pending'
            AND notified_at IS NULL AND channel<>'local' ORDER BY id LIMIT 1""").fetchone()
        if row is None:
            return None
        task = state.db.execute("SELECT task FROM tasks WHERE id=?", (row["task_id"],)).fetchone()
        if task is None:
            state.db.execute("UPDATE approvals SET status='cancelled', decided_at=? WHERE id=?",
                             (time.time(), row["id"]))
            return 1
        now = time.time()
        with state.write_transaction():
            cur = state.db.execute("""UPDATE approvals SET notified_at=?
                WHERE id=? AND notified_at IS NULL AND status='pending'""", (now, row["id"]))
            if not cur.rowcount:
                return 1
            # One durable control record per approval request: an uncertain
            # send is never retried automatically, so the user never receives
            # the same request twice.
            state.db.execute("""INSERT OR IGNORE INTO slack_controls(event_id,action,task_id,created)
                VALUES (?,?,?,?)""", (f"approval:{row['id']}", "approval_request", row["task_id"], now))
        channel = row["channel"] if row["channel"].startswith("D") else self.config.user_id
        minutes = max(1, int(round((row["expires_at"] - now) / 60)))
        text = (
            f"任务 #{row['task_id']} 的常规接口均受限。是否允许本次使用收费接口 "
            f"{row['candidate_alias']}（模型 {row['candidate_model']}）？"
            f"{row['fee_info']}。请在 {minutes} 分钟内回复 ‘允许 #{row['task_id']}’ 或 "
            f"‘拒绝 #{row['task_id']}’。\n"
            f"切换原因：{row['reason']}。\n"
            f"将发送的上下文：{row['context_scope']}。"
        )
        try:
            response = web.chat_postMessage(channel=channel, text=text, mrkdwn=False,
                                            parse="none", unfurl_links=False, unfurl_media=False)
            ts = _response_field(response, "ts")
            actual_channel = _response_field(response, "channel")
            if isinstance(actual_channel, str) and actual_channel:
                channel = actual_channel
        except Exception:
            # The request may or may not have reached Slack. Never resend it
            # automatically; the stored request simply stays unanswered.
            print(f"Slack: approval prompt delivery unconfirmed for task {row['task_id']}.",
                  file=sys.stderr)
            return 5
        with state.write_transaction():
            state.db.execute("""UPDATE approvals SET message_channel=?, message_ts=? WHERE id=?""",
                             (channel, ts if isinstance(ts, str) and ts else None, row["id"]))
        return 1

    def deliver_one(self, state: State, web) -> float:
        """Send a receipt for slow jobs or a single terminal reply. No lock during network I/O."""
        self.check_binding()
        approval_delay = self._deliver_approval(state, web)
        if approval_delay is not None:
            return approval_delay
        channel_slots = ",".join("?" for _ in self.config.channel_ids) or "NULL"
        row = state.db.execute(f"""
            SELECT m.task_id,m.channel,m.thread_ts,m.delivery,t.status,t.result,
                   COALESCE(b.browser_outcome, m.browser_outcome) AS browser_outcome,
                   COALESCE(b.browser_reason, m.browser_reason) AS browser_reason,
                   b.final_url,b.title,b.read_at,b.sources
            FROM slack_messages m JOIN tasks t ON t.id=m.task_id
            LEFT JOIN browser_tasks b ON b.task_id=m.task_id
            WHERE m.app_id=? AND m.team_id=? AND m.user_id=? AND m.bot_id=?
              AND (substr(m.channel,1,1)='D' OR m.channel IN ({channel_slots}))
              AND (m.delivery='pending' OR
                   (m.delivery='waiting' AND t.status NOT IN ('queued','running','awaiting_approval')))
            ORDER BY m.task_id LIMIT 1
        """, (*self.binding, *self.config.channel_ids)).fetchone()
        if row is None:
            return 1
        # Waiting for a paid-fallback decision is not a final outcome: the
        # receipt may be sent, but the terminal reply must wait for the decision.
        final = row["status"] not in ("queued", "running", "awaiting_approval")
        task_id = row["task_id"]

        def mark(delivery):
            state.db.execute("UPDATE slack_messages SET delivery=? WHERE task_id=?", (delivery, task_id))

        # The bridge lock serializes senders. Reserve before posting so a crash
        # after Slack accepted a reply cannot cause an automatic duplicate.
        with state.write_transaction():
            self.check_binding()
            mark("sending" if final else "waiting")
        try:
            web.chat_postMessage(channel=row["channel"], thread_ts=row["thread_ts"],
                                 text=_reply(row, self.config.channel_results), mrkdwn=False, parse="none",
                                 unfurl_links=False, unfurl_media=False)
        except Exception as exc:
            response = getattr(exc, "response", None)
            if getattr(response, "status_code", None) == 429:
                mark(row["delivery"])
                delay = response.headers.get("Retry-After", "")
                return max(1, int(delay)) if _matches(delay, "[0-9]{1,6}") else 30
            if final:
                mark("unconfirmed")
            print(f"Slack: delivery unconfirmed for task {task_id}. Check local status.", file=sys.stderr)
        else:
            if final:
                mark("sent")
        return 1


def _status(home: Path) -> None:
    # Read-only view: never migrate or write the database just to report status.
    state = State(home, migrate=False)
    with closing(state.db):
        db = state.db
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='slack_messages'").fetchone():
            print("[]")
            return
        # Read-only status must also work on a legacy or partially migrated
        # home. Inspect the schema instead of writing or requiring new tables.
        message_columns = {row["name"] for row in db.execute("PRAGMA table_info(slack_messages)")}
        browser_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='browser_tasks'").fetchone()
        browser_columns = ({row["name"] for row in db.execute("PRAGMA table_info(browser_tasks)")}
                           if browser_table else set())

        def column(table_alias: str, name: str) -> str:
            if table_alias == "m":
                return f"m.{name}" if name in message_columns else "NULL"
            return f"b.{name}" if name in browser_columns else "NULL"

        join = "LEFT JOIN browser_tasks b ON b.task_id=m.task_id" if browser_table else ""
        rows = db.execute(f"""SELECT m.task_id,t.status,m.delivery,
                   COALESCE({column('b', 'browser_outcome')},{column('m', 'browser_outcome')}) AS browser_outcome,
                   COALESCE({column('b', 'browser_reason')},{column('m', 'browser_reason')}) AS browser_reason
            FROM slack_messages m JOIN tasks t ON t.id=m.task_id
            {join}
            ORDER BY m.task_id DESC LIMIT 30""")
        print(json.dumps([dict(row) for row in rows], indent=2))


def run(home: Path, action: str, app_token: str, bot_token: str) -> None:
    if action == "status":
        _status(home)
        return
    config = load_slack_config(read_config(home))
    if config is None:
        raise ValueError("Slack disabled. Configure [slack] and enable it in config.toml")
    if not app_token.startswith("xapp-") or not bot_token.startswith("xoxb-"):
        raise ValueError("Set VARDNOX_SLACK_APP_TOKEN and VARDNOX_SLACK_BOT_TOKEN for the Slack bridge")
    try:
        from slack_sdk.socket_mode.websocket_client import SocketModeClient
        from slack_sdk.web import WebClient
    except ImportError:
        raise RuntimeError("Install the Slack extra in this environment: pip install '.[slack]'") from None

    # SDK exceptions and logs may include response bodies or temporary WebSocket URLs.
    logger = logging.Logger("vardnox.slack")
    logger.disabled = True
    logging.getLogger("websocket").disabled = True
    web = WebClient(token=bot_token, timeout=10, retry_handlers=[], logger=logger)
    try:
        identity = web.auth_test()
    except Exception:
        raise RuntimeError("Slack auth.test failed. Check the bot token and network.") from None
    if (identity.get("team_id") != config.team_id or not identity.get("bot_id")
            or identity.get("user_id") == config.user_id):
        raise ValueError("Slack bot identity does not match the workspace or owner configuration")
    if config.channel_ids and not _matches(identity.get("user_id"), "[UW][A-Z0-9]+"):
        raise ValueError("Slack bot user ID required for channel mentions")
    if action == "check":
        try:
            url = web.apps_connections_open(app_token=app_token).get("url")
            if not isinstance(url, str) or not url.startswith("wss://"):
                raise ValueError("No Socket Mode URL")
        except Exception:
            raise RuntimeError("Slack apps.connections.open failed. Check Socket Mode and the app token.") from None
        print("Slack bot workspace and Socket Mode URL checks passed. DM delivery not tested.")
        return

    bridge = Bridge(home, config, identity["bot_id"], bot_user_id=identity.get("user_id"))
    with (home / "runtime/slack.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("A Slack bridge already owns this home") from None
        state = State(home)
        with closing(state.db):
            _prepare(state)
            opened = Event()
            client = SocketModeClient(
                app_token=app_token, web_client=web, logger=logger,
                concurrency=1, ping_interval=5, trace_enabled=False,
                on_open_listeners=[lambda ws: opened.set()],
                on_error_listeners=[lambda ws, error: print(
                    "Slack socket error:", type(error).__name__, file=sys.stderr, flush=True)],
            )

            def socket_ready():
                session = client.current_session
                sock = session.sock if session is not None else None
                return sock is not None and bool(sock.connected)
            with closing(client):
                client.socket_mode_request_listeners.append(bridge.receive)
                try:
                    client.connect()
                    if not opened.wait(15) or not socket_ready():
                        raise RuntimeError("WebSocket handshake failed")
                except Exception:
                    raise RuntimeError("Slack connection failed. Check Socket Mode, app token and network.") from None
                print("Slack bridge connected. Run the worker separately to execute tasks.", flush=True)
                connected = True
                while True:
                    if connected != socket_ready():
                        connected = not connected
                        print("Slack reconnected." if connected else "Slack disconnected. Waiting for SDK reconnect.",
                              file=sys.stderr)
                    if connected:
                        time.sleep(bridge.deliver_one(state, web))
                    else:
                        bridge.check_binding()
                        time.sleep(1)
