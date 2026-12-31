"""Optional single-owner Slack DM and explicit-channel mention bridge."""

import fcntl
import json
import logging
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .core import outbox, service_state
from .core.browser import PageUrlError, normalize_page_url
from .core.governance import read_config
from .core.models import ModelConfigError, load_models_config
from .core.policy import load_policy, utc_day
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
    if state.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deliveries'").fetchone():
        state.db.execute("""UPDATE deliveries SET state='unconfirmed',updated=?
            WHERE state='sending'""", (time.time(),))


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


def _reply_meta(row, channel_results: bool = False) -> tuple[str, str]:
    """Return (text, display_kind) where kind is full, truncated or status_only."""
    text = _reply(row, channel_results)
    if row["status"] != "succeeded":
        return text, "status_only"
    if not row["channel"].startswith("D") and not channel_results:
        return text, "status_only"
    if len(text) >= 4000 and "Full reply: vardnox status" in text:
        return text, "truncated"
    return text, "full"


_STATUS_USAGE = "用法：发送 状态 查看入口与队列概况，或发送 状态 #任务号 查看本人该私信任务。"
_STATUS_EXACT = re.compile(r"^状态$")
_STATUS_NUMBER = re.compile(r"^状态\s+#([0-9]{1,18})$")
_STATUS_BAD = re.compile(r"^状态\s*#")
_STATUS_REASONS = {
    "consecutive_failures": "连续失败暂停",
    "clock_rollback": "时钟异常暂停",
    "daily_budget": "当日额度已用尽（UTC 换日后恢复）",
}
_DELIVERY_STATE_TEXT = {
    "pending": "待发送", "sending": "发送中", "sent": "已发送",
    "unconfirmed": "未确认", "failed": "失败", "cancelled": "已取消",
}
_ERROR_TEXT = {
    "context": "任务上下文不可用", "auth": "模型认证失败", "quota": "模型额度耗尽",
    "rate_limit": "模型限流", "network": "网络连接失败", "timeout": "执行超时",
    "process_exit": "执行进程异常退出", "no_reply": "模型没有返回内容",
    "invalid_reply": "模型返回内容无法读取", "local_io": "本地读写失败",
    "interrupted": "执行被中断，扣费情况待核对", "all_unavailable": "没有可用的模型候选",
    "daily_budget": "当日调用额度已用尽", "approval_denied": "收费调用被拒绝",
    "approval_expired": "收费审批已过期", "approval_config_changed": "收费候选配置已变化",
    "browser_denied": "浏览授权已变化，未访问网页", "browser_unavailable": "页面未能读取",
    "browser_no_read": "未取得可信读取记录", "browser_record": "读取记录与任务不符",
    "browser_runtime": "浏览器运行时异常", "browser_preflight": "浏览器预检失败",
    "browser_busy": "浏览器正忙", "unknown": "执行失败，原因未知",
}


def _parse_status(text: str):
    """Return (is_command, task_id, valid). Only trimmed exact forms match."""
    stripped = text.strip()
    if _STATUS_EXACT.match(stripped):
        return True, None, True
    match = _STATUS_NUMBER.match(stripped)
    if match:
        task_id = int(match.group(1))
        if task_id > 0:
            return True, task_id, True
        return True, None, False
    if _STATUS_BAD.match(stripped):
        return True, None, False
    return False, None, True


def _age_text(seconds: float) -> str:
    if seconds < 0:
        return "未知"
    if seconds < 60:
        return f"{int(seconds)} 秒前"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    return f"{int(seconds // 3600)} 小时前"


def _utc_text(stamp) -> str:
    if stamp is None:
        return "未知"
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _candidate_summary(state: State, config: dict, now: float) -> str:
    try:
        catalog = load_models_config(config)
    except (ModelConfigError, ValueError):
        return "模型配置无效，请检查 [models] 与 [providers]"
    if catalog.legacy:
        return "未配置候选（沿用 Harness 原生模型）"
    cooldowns = state.policy.cooldowns(now)
    items = []
    for candidate in catalog.candidates:
        if not candidate.enabled:
            status = "已禁用"
        elif not candidate.credential_present:
            status = "缺少凭据"
        elif cooldowns.get(candidate.pool_key, 0) > now:
            status = "冷却中"
        elif candidate.permission == "paid":
            status = "需要逐次审批"
        else:
            status = "可用"
        items.append(f"{candidate.alias} {status}")
    return "；".join(items) if items else "无候选"


def _unconfirmed_summary(state: State, binding, now: float) -> str:
    items = []
    try:
        rows = state.db.execute("""SELECT task_id,category,state FROM deliveries
            WHERE app_id=? AND team_id=? AND user_id=? AND bot_id=?
              AND state IN ('unconfirmed','failed') ORDER BY id DESC LIMIT 20""", binding).fetchall()
        seen = set()
        for row in rows:
            if row["task_id"] is None or row["task_id"] in seen:
                continue
            seen.add(row["task_id"])
            stage = {"receipt": "回执", "terminal": "终态", "reconcile": "核对提示"}.get(
                row["category"], row["category"])
            items.append(f"任务 #{row['task_id']}（{stage}{'未确认' if row['state'] == 'unconfirmed' else '失败'}）")
            if len(items) >= 5:
                break
        if not items:
            legacy = state.db.execute("""SELECT task_id FROM slack_messages
                WHERE app_id=? AND team_id=? AND user_id=? AND bot_id=?
                  AND delivery='unconfirmed' ORDER BY task_id DESC LIMIT 5""", binding).fetchall()
            items = [f"任务 #{row['task_id']}（旧投递未确认）" for row in legacy]
    except sqlite3.OperationalError:
        pass
    return "、".join(items) if items else "无"


def _status_reply(state: State, config: dict, binding, now: float) -> str:
    lines = []
    bridge = service_state.bridge_snapshot(state.db, now)
    if bridge["status"] == "running":
        lines.append(f"入口：Slack 桥接在线（心跳 {_age_text(bridge['heartbeat_age'])}）")
    elif bridge["status"] == "stale":
        lines.append(f"入口：Slack 桥接心跳已过期（{_age_text(bridge['heartbeat_age'])}）")
    elif bridge["status"] == "stopped":
        lines.append("入口：Slack 桥接已停止")
    else:
        lines.append("入口：在线（本次查询由入口处理，未记录心跳）")
    worker = service_state.worker_snapshot(state.db, now, role=state.role)
    if worker["status"] == "running":
        line = f"执行器：运行中（心跳 {_age_text(worker['heartbeat_age'])}）"
        if worker["current_task"] is not None:
            line += f"，当前任务 #{worker['current_task']}"
        if worker["overdue"]:
            line += "；任务已超过执行截止点，待核对，不会自动重放"
        lines.append(line)
    elif worker["status"] == "stale":
        lines.append(f"执行器：心跳已过期（{_age_text(worker['heartbeat_age'])}），任务仍在等待，请检查主机 worker")
    elif worker["status"] == "stopped":
        lines.append("执行器：已停止，排队任务不会被领取")
    else:
        lines.append("执行器：未启动或状态未知")
    enabled = config.get("execution_enabled") is True
    lines.append("执行开关：" + ("已开启" if enabled else "已关闭"))
    counts = {row["status"]: row["count"] for row in state.db.execute(
        """SELECT status,count(*) AS count FROM tasks
           WHERE status IN ('queued','running','awaiting_approval') GROUP BY status""")}
    waiting = counts.get("queued", 0) + counts.get("awaiting_approval", 0)
    extra = f"（含待审批 {counts.get('awaiting_approval', 0)}）" if counts.get("awaiting_approval") else ""
    lines.append(f"等待：{waiting}{extra} · 执行中：{counts.get('running', 0)}")
    reasons = state.policy.reasons(now)
    lines.append("暂停原因：" + ("、".join(_STATUS_REASONS.get(r, r) for r in reasons) if reasons else "无"))
    row = state.policy.row()
    used = state.policy.used(utc_day(now))
    remaining = max(0, row["daily_call_limit"] - used)
    lines.append(f"今日剩余尝试：{remaining} 次（UTC 日）")
    if state.role is not None:
        from .core.policy import Policy
        for role in ("chat", "research"):
            counts_by_role = {r["status"]: r["count"] for r in state.db.execute(
                "SELECT status,count(*) count FROM tasks WHERE queue_role=? GROUP BY status", (role,))}
            presence = service_state.worker_snapshot(state.db, now, role=role)
            label = "聊天" if role == "chat" else "研究"
            p = Policy(state.db, role)
            available = max(0, p.row()["daily_call_limit"] - p.used(utc_day(now)))
            active = presence["current_task"]
            active_text = f"，当前 #{active}" if active is not None else ""
            latest = state.db.execute("SELECT id,status,error_code FROM tasks WHERE queue_role=? ORDER BY id DESC LIMIT 1", (role,)).fetchone()
            latest_text = f"，最近 #{latest['id']} {latest['status']}" if latest else ""
            if latest and latest["error_code"]:
                latest_text += "（" + _ERROR_TEXT.get(latest["error_code"], "执行未完成") + "）"
            next_due = state.db.execute("SELECT min(next_due) FROM schedules WHERE queue_role=? AND enabled=1 AND auto_pause_reason IS NULL", (role,)).fetchone()[0]
            next_text = f"，下次 {_utc_text(next_due)}" if next_due else ""
            reasons = p.reasons(now)
            paused = "，暂停：" + "、".join(_STATUS_REASONS.get(r,r) for r in reasons) if reasons else ""
            lines.append(f"{label}：{presence['status']}{active_text}，等待 {counts_by_role.get('queued',0)}，执行中 {counts_by_role.get('running',0)}，今日剩余 {available}{latest_text}{next_text}{paused}")
    lines.append("模型候选：" + _candidate_summary(state, config, now))
    lines.append("未确认投递：" + _unconfirmed_summary(state, binding, now))
    return "\n".join(lines)


def _task_status_reply(state: State, config: dict, binding, channel: str,
                       task_id: int, now: float) -> str:
    row = state.db.execute("""SELECT t.* FROM tasks t JOIN slack_messages m ON m.task_id=t.id
        WHERE t.id=? AND m.app_id=? AND m.team_id=? AND m.user_id=? AND m.bot_id=?
          AND m.channel=? AND substr(m.channel,1,1)='D' AND m.kind IN ('chat','browser','delegation')""",
                           (task_id, *binding, channel)).fetchone()
    if row is None and state.role == "chat" and channel.startswith("D"):
        # Status metadata only: never expose background prompt, result, credentials or context.
        public = state.db.execute("SELECT id,status,error_code,due,started,finished FROM tasks WHERE id=? AND queue_role='research'", (task_id,)).fetchone()
        if public is not None:
            when = public["finished"] or public["started"] or public["due"]
            reason = _ERROR_TEXT.get(public["error_code"], "执行未完成" if public["error_code"] else "无")
            return f"研究任务 #{task_id} · {public['status']}\n最近变化：{_utc_text(when)}\n原因：{reason}"
    if row is None:
        return "该任务号不可查询。"
    status_text = {
        "queued": "等待执行", "running": "执行中", "awaiting_approval": "等待收费审批",
        "needs_input": "等待补充输入", "succeeded": "成功", "failed": "失败",
        "cancelled": "已取消", "interrupted": "已中断",
    }.get(row["status"], row["status"])
    lines = [f"任务 #{task_id} · {status_text}"]
    # Recent change: newest attempt if any, otherwise task timestamps.
    change = None
    try:
        attempt = state.db.execute("""SELECT attempt_no,outcome,error_code,finished_at,charged_at
            FROM call_attempts WHERE task_id=? ORDER BY id DESC LIMIT 1""", (task_id,)).fetchone()
    except sqlite3.OperationalError:
        attempt = None
    if attempt is not None:
        change = f"第 {attempt['attempt_no']} 次尝试：{attempt['outcome'] or '已开始'}（{_utc_text(attempt['finished_at'] or attempt['charged_at'])}）"
    elif row["finished"]:
        change = f"结束于 {_utc_text(row['finished'])}"
    elif row["started"]:
        change = f"开始于 {_utc_text(row['started'])}"
    elif row["due"]:
        change = f"计划时间 {_utc_text(row['due'])}"
    if change:
        lines.append("最近变化：" + change)
    reason = _ERROR_TEXT.get(row["error_code"], "无" if not row["error_code"] else "执行未完成")
    if row["status"] == "awaiting_approval":
        approval = state.approval_for_task(task_id, statuses=("pending", "approved"))
        if approval is not None:
            reason = (f"等待收费审批（候选 {approval['candidate_alias']}，"
                      f"截止 {_utc_text(approval['expires_at'])}）")
    elif row["status"] == "needs_input":
        reason = "缺少必要输入"
    elif row["status"] == "queued":
        reasons = state.policy.reasons(now)
        if reasons:
            reason = "、".join(_STATUS_REASONS.get(r, r) for r in reasons)
        elif config.get("execution_enabled") is not True:
            reason = "执行开关已关闭"
    lines.append("原因：" + reason)
    worker = service_state.worker_snapshot(state.db, now, role=state.role)
    if row["status"] == "awaiting_approval":
        action = f"在原审批线程回复 允许 #{task_id} 或 拒绝 #{task_id}"
    elif row["status"] == "running":
        action = "等待完成；若心跳过期请检查主机 worker"
    elif row["status"] == "queued":
        if config.get("execution_enabled") is not True:
            action = "开启执行开关并启动 worker"
        elif worker["status"] in ("stale", "stopped", "unknown"):
            action = "检查主机 worker 是否运行"
        else:
            action = "等待执行"
    elif row["status"] == "needs_input":
        action = "在同一私信补充缺少的输入（输入 名称=路径）"
    elif row["status"] == "succeeded":
        action = "无需操作"
    else:
        action = "核对后重新提交"
    lines.append("可采取的动作：" + action)
    receipt = outbox.receipt_row(state.db, task_id)
    terminal = outbox.terminal_row(state.db, task_id)
    parts = []
    if receipt is not None:
        parts.append("回执" + _DELIVERY_STATE_TEXT.get(receipt["state"], receipt["state"]))
    if terminal is not None:
        parts.append("终态" + _DELIVERY_STATE_TEXT.get(terminal["state"], terminal["state"]))
    if not parts:
        legacy = state.db.execute("SELECT delivery FROM slack_messages WHERE task_id=?",
                                  (task_id,)).fetchone()
        delivery = legacy["delivery"] if legacy else "pending"
        if delivery == "waiting":
            parts.append("回执已发送，终态待发送")
        elif delivery == "pending":
            parts.append("待发送")
        else:
            parts.append(_DELIVERY_STATE_TEXT.get(delivery, delivery))
    lines.append("投递状态：" + " · ".join(parts))
    return "\n".join(lines)


def _reply(row, channel_results: bool = False) -> str:
    prefix = f"Task #{row['task_id']} · {row['status']}"
    if row["status"] == "cancelled":
        notice = _browser_notice_row(row)
        if notice:
            # Channel browsing requests never get page text; only this notice.
            return prefix + "\n" + notice
        return prefix  # Ordinary cancellations stay terse.
    if row["status"] == "needs_input":
        return prefix + "\n" + (row["result"] or "请补充必要输入。")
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

    def _handle_status(self, state: State, event_id: str, event: dict, task_id,
                       valid: bool, now: float) -> None:
        if state.db.execute("SELECT 1 FROM slack_controls WHERE event_id=?", (event_id,)).fetchone():
            return
        if not valid:
            response = _STATUS_USAGE
        else:
            try:
                config = read_config(self.home)
            except (OSError, ValueError):
                config = {}
            if task_id is None:
                response = _status_reply(state, config, self.binding, now)
            else:
                response = _task_status_reply(state, config, self.binding, event["channel"],
                                              task_id, now)
        state.db.execute("""INSERT OR IGNORE INTO slack_controls(event_id,action,task_id,created)
            VALUES (?,?,?,?)""", (event_id, "status_query", task_id, now))
        state.db.execute("""INSERT OR IGNORE INTO slack_queries
            (event_id,app_id,team_id,user_id,bot_id,channel,query,task_id,response,created)
            VALUES (?,?,?,?,?,?,?,?,?,?)""", (
            event_id, *self.binding, event["channel"], event["text"].strip(), task_id, response, now))
        outbox.create_delivery(
            state.db, task_id=None, event_id=event_id, binding=self.binding,
            channel=event["channel"], thread_ts=event.get("thread_ts") or event["ts"],
            category="query", version=1, payload=response, display_kind="query", now=now)

    def _queue_receipt(self, state: State, task_id: int, event_id: str, event: dict,
                       now: float) -> None:
        outbox.create_delivery(
            state.db, task_id=task_id, event_id=event_id, binding=self.binding,
            channel=event["channel"], thread_ts=event.get("thread_ts") or event["ts"],
            category="receipt", version=1, now=now)

    def _handle_notice(self, state: State, event_id: str, event: dict, text: str,
                       now: float) -> None:
        if state.db.execute("SELECT 1 FROM slack_controls WHERE event_id=?", (event_id,)).fetchone():
            return
        state.db.execute("""INSERT OR IGNORE INTO slack_controls(event_id,action,task_id,created)
            VALUES (?,?,?,?)""", (event_id, "notice", None, now))
        state.db.execute("""INSERT OR IGNORE INTO slack_queries
            (event_id,app_id,team_id,user_id,bot_id,channel,query,task_id,response,created)
            VALUES (?,?,?,?,?,?,?,?,?,?)""", (
            event_id, *self.binding, event["channel"], event["text"].strip()[:200], None, text, now))
        outbox.create_delivery(
            state.db, task_id=None, event_id=event_id, binding=self.binding,
            channel=event["channel"], thread_ts=event.get("thread_ts") or event["ts"],
            category="query", version=1, payload=text, display_kind="notice", now=now)

    def _handle_delegation(self, state: State, event_id: str, event: dict, conv: tuple,
                           text: str, now: float, config: dict) -> bool:
        """Route a delegation message. Returns True when handled here."""
        from .core import delegation
        try:
            dcfg = delegation.load_delegation_config(config, self.home)
        except ValueError:
            if "delegation" in config:
                self._handle_notice(state, event_id, event,
                                    "委派配置无效，请检查 [delegation] 配置。", now)
                return True
            return False
        if not dcfg.enabled:
            return False
        if state.db.execute("SELECT 1 FROM slack_controls WHERE event_id=?", (event_id,)).fetchone():
            return True
        channel = event["channel"]
        direct = channel.startswith("D")
        parsed = delegation.classify_intent(text, direct=direct, enabled=True)
        if parsed is None:
            return False
        intent = parsed["intent"]
        owner = self.binding[2]
        binding_key = ":".join(self.binding)
        thread_ts = event.get("thread_ts") or event["ts"]
        if intent == "quoted":
            self._handle_notice(state, event_id, event,
                                "引用的内容不会触发任务、执行或调度。", now)
            return True
        if intent == "discussion":
            self._handle_notice(state, event_id, event,
                                "这是讨论，不会创建任务、调用模型或启用调度。", now)
            return True
        if intent == "negated":
            self._handle_notice(state, event_id, event,
                                "已收到，不执行任何操作，也不创建周期规则。", now)
            return True
        if intent == "save_plan":
            run = state.db.execute("""SELECT * FROM runs WHERE owner=? AND binding=?
                AND status='succeeded' ORDER BY id DESC LIMIT 1""", (owner, binding_key)).fetchone()
            if run is None:
                self._handle_notice(state, event_id, event, "没有可保存的成功方案。", now)
                return True
            try:
                saved = delegation.save_run_as_plan(state, run["id"], owner, parsed.get("name"))
            except delegation.DelegationError as exc:
                self._handle_notice(state, event_id, event, f"无法保存方案：{exc.code}", now)
                return True
            self._handle_notice(state, event_id, event,
                                f"已保存为方案 #{saved['saved_plan_id']}（{saved['name']}）。"
                                f"未启用任何定时规则。", now)
            return True
        if intent == "view_plan":
            row = state.db.execute("SELECT * FROM saved_plans WHERE id=? AND owner=?",
                                   (parsed["saved_plan_id"], owner)).fetchone()
            if row is None:
                self._handle_notice(state, event_id, event, "方案不存在或不可查询。", now)
                return True
            self._handle_notice(state, event_id, event,
                                f"方案 #{row['id']}：{row['goal_text']}\n{row['plan']}", now)
            return True
        if intent == "view_run":
            row = state.db.execute("SELECT * FROM runs WHERE id=? AND owner=? AND binding=?",
                                   (parsed["run_id"], owner, binding_key)).fetchone()
            if row is None:
                self._handle_notice(state, event_id, event, "任务不存在或不可查询。", now)
                return True
            if row["result"]:
                try:
                    body = delegation._render_result(json.loads(row["result"]))
                except ValueError:
                    body = "结果不可读取。"
            else:
                body = f"状态：{row['status']}"
            self._handle_notice(state, event_id, event, f"运行 #{row['id']}（{row['status']}）\n{body}", now)
            return True
        # Supplementing a goal that is waiting for key input.
        goal_text, inputs = delegation.parse_input_lines(text)
        if inputs:
            waiting = delegation.find_needs_input_goal(state, binding_key, owner, channel)
            if waiting is not None:
                if not state.db.execute("SELECT 1 FROM slack_controls WHERE event_id=?",
                                        (event_id,)).fetchone():
                    state.db.execute("""INSERT OR IGNORE INTO slack_controls
                        (event_id,action,task_id,created) VALUES (?,?,?,?)""",
                                     (event_id, "delegation_input", None, now))
                    delegation.resume_needs_input(
                        state, config, self.home, waiting, inputs, now=now)
                return True
        if intent == "execute_saved":
            result = delegation.submit_goal(
                state, config, self.home, owner=owner, binding=binding_key, channel=channel,
                thread_ts=thread_ts, request_text=text, goal_text=text, intent="execute",
                inputs=inputs, event_id=event_id, window_start=parsed.get("window_start"),
                window_end=parsed.get("window_end"), saved_plan_id=parsed["saved_plan_id"],
                now=now)
            if result.get("reused"):
                row = state.db.execute("SELECT status FROM runs WHERE id=?",
                                       (result["run_id"],)).fetchone()
                self._handle_notice(state, event_id, event,
                                    f"已复用运行 #{result['run_id']}（{row['status']}）。", now)
                return True
            if result.get("task_id"):
                _insert_message(state, event_id, self.binding, event, task_id=result["task_id"],
                                conv=conv, kind="delegation")
                self._queue_receipt(state, result["task_id"], event_id, event, now)
            return True
        if intent == "periodic":
            try:
                periodic = delegation.parse_periodic(text, "UTC")
            except delegation.DelegationError as exc:
                self._handle_notice(state, event_id, event, f"周期委托缺少条件：{exc.code}", now)
                return True
            # Explicit periodic request after a saved plan: create rule directly.
            if "变化" in text and not inputs:
                saved = state.db.execute("""SELECT * FROM saved_plans WHERE owner=? ORDER BY id DESC
                    LIMIT 1""", (owner,)).fetchone()
                if saved is not None:
                    try:
                        rule = delegation.create_rule_from_saved_plan(
                            state, owner, binding_key, saved["id"], periodic,
                            notify="changes", now=now)
                    except delegation.DelegationError as exc:
                        self._handle_notice(state, event_id, event,
                                            f"无法创建规则：{exc.code}", now)
                        return True
                    self._handle_notice(
                        state, event_id, event,
                        f"已创建周期规则 #{rule['id']}：时区 {rule['timezone']}，"
                        f"下次运行 {delegation._format_utc(rule['next_due'])}"
                        f"（{delegation._format_local(rule['next_due'], rule['timezone'])}）。"
                        f"仅通知变化；暂停：vardnox rule pause {rule['id']}。", now)
                    return True
            result = delegation.submit_goal(
                state, config, self.home, owner=owner, binding=binding_key, channel=channel,
                thread_ts=thread_ts, request_text=text, goal_text=goal_text or text,
                intent="periodic", inputs=inputs, event_id=event_id, now=now)
            if result.get("reused"):
                self._handle_notice(state, event_id, event,
                                    f"已复用运行 #{result['run_id']}。", now)
                return True
            if result.get("task_id"):
                _insert_message(state, event_id, self.binding, event, task_id=result["task_id"],
                                conv=conv, kind="delegation")
                self._queue_receipt(state, result["task_id"], event_id, event, now)
            return True
        # Execute / plan-only goal. Missing key input keeps the goal id and asks.
        goal_text = goal_text or text.strip()
        plan_only = intent == "plan_only"
        if not plan_only and not inputs and re.search(
                r"(两份|日程|文件|表格|附件|文档|清单|数据源|材料)", goal_text):
            result = delegation.submit_goal(
                state, config, self.home, owner=owner, binding=binding_key, channel=channel,
                thread_ts=thread_ts, request_text=text, goal_text=goal_text,
                intent="needs_input", inputs={}, event_id=event_id, now=now)
        else:
            result = delegation.submit_goal(
                state, config, self.home, owner=owner, binding=binding_key, channel=channel,
                thread_ts=thread_ts, request_text=text, goal_text=goal_text,
                intent="plan_only" if plan_only else "execute", inputs=inputs,
                event_id=event_id, plan_only=plan_only, now=now)
        if result.get("reused"):
            row = state.db.execute("SELECT status FROM runs WHERE id=?",
                                   (result["run_id"],)).fetchone()
            self._handle_notice(state, event_id, event,
                                f"已复用运行 #{result['run_id']}（{row['status']}）。", now)
            return True
        if result.get("task_id"):
            _insert_message(state, event_id, self.binding, event, task_id=result["task_id"],
                            conv=conv, kind="delegation")
            self._queue_receipt(state, result["task_id"], event_id, event, now)
        return True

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

        is_status, status_task, status_valid = _parse_status(text)
        if is_status:
            # Admin status commands never create tasks and never touch budgets.
            # Channels do not execute admin commands at all.
            if direct:
                self._handle_status(state, event_id, event, status_task, status_valid, now)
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
        if self._handle_delegation(state, event_id, event, conv, text, now, config):
            return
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
            self._queue_receipt(state, task_id, event_id, event, now)
            return
        if mode == "public_web":
            is_web, query, seed_url, code = parse_public_web_request(text)
            if not is_web:
                task_id = state.enqueue(text, now)
                _insert_message(state, event_id, self.binding, event, task_id=task_id, conv=conv)
                self._queue_receipt(state, task_id, event_id, event, now)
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
            self._queue_receipt(state, task_id, event_id, event, now)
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
            self._queue_receipt(state, task_id, event_id, event, now)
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
        self._queue_receipt(state, task_id, event_id, event, now)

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

    _PERMANENT_ERRORS = {
        "channel_not_found", "not_in_channel", "is_archived", "invalid_auth",
        "account_inactive", "token_revoked", "token_expired", "missing_scope",
        "not_allowed_token_type", "user_not_found",
    }

    def _rate_limit_delay(self, exc) -> int | None:
        response = getattr(exc, "response", None)
        if getattr(response, "status_code", None) != 429:
            return None
        headers = getattr(response, "headers", {}) or {}
        delay = headers.get("Retry-After", "") if hasattr(headers, "get") else ""
        return max(1, int(delay)) if _matches(delay, "[0-9]{1,6}") else 60

    def _permanent_error(self, exc) -> str | None:
        response = getattr(exc, "response", None)
        error = None
        if isinstance(response, dict):
            error = response.get("error")
        elif response is not None:
            getter = getattr(response, "get", None)
            if callable(getter):
                try:
                    error = getter("error")
                except Exception:
                    error = None
        return error if error in self._PERMANENT_ERRORS else None

    def _post_delivery(self, state: State, web, delivery: dict, text: str, *,
                       delivery_after: str | None = None, touch_message: bool = True) -> float:
        """Reserve, send and record one outbox row. Returns sleep seconds."""
        delivery_id = delivery["id"]
        task_id = delivery["task_id"]
        channel = delivery["channel"]
        thread_ts = delivery["thread_ts"]
        now = time.time()
        with state.write_transaction():
            self.check_binding()
            previous = None
            if touch_message and task_id is not None:
                row = state.db.execute("SELECT delivery FROM slack_messages WHERE task_id=?",
                                       (task_id,)).fetchone()
                previous = row["delivery"] if row else None
                state.db.execute("UPDATE slack_messages SET delivery='sending' WHERE task_id=?",
                                 (task_id,))
            if not outbox.claim(state.db, delivery_id, now):
                if touch_message and task_id is not None and previous is not None:
                    state.db.execute("UPDATE slack_messages SET delivery=? WHERE task_id=?",
                                     (previous, task_id))
                return 0.05
        try:
            response = web.chat_postMessage(
                channel=channel, thread_ts=thread_ts, text=text, mrkdwn=False,
                parse="none", unfurl_links=False, unfurl_media=False)
        except Exception as exc:
            now = time.time()
            delay = self._rate_limit_delay(exc)
            if delay is not None:
                with state.write_transaction():
                    outbox.reschedule(state.db, delivery_id, now + delay, "rate_limited", now)
                    outbox.set_channel_backoff(state.db, channel, now + delay, "rate_limited", now)
                    if touch_message and task_id is not None and previous is not None:
                        state.db.execute("UPDATE slack_messages SET delivery=? WHERE task_id=?",
                                         (previous, task_id))
                return delay
            permanent = self._permanent_error(exc)
            with state.write_transaction():
                if permanent:
                    outbox.mark_failed(state.db, delivery_id, permanent, now)
                    outbox.alert(state.db, task_id, delivery_id, "permanent:" + permanent, now)
                    reason = "permanent rejection"
                else:
                    outbox.mark_unconfirmed(state.db, delivery_id, "send_uncertain", now)
                    outbox.alert(state.db, task_id, delivery_id, "unconfirmed", now)
                    reason = "unconfirmed"
                if touch_message and task_id is not None:
                    state.db.execute("UPDATE slack_messages SET delivery='unconfirmed' WHERE task_id=?",
                                     (task_id,))
            print(f"Slack: {delivery.get('category', 'message')} delivery {reason} for task {task_id}.",
                  file=sys.stderr)
            return 1
        now = time.time()
        ts = _response_field(response, "ts")
        actual_channel = _response_field(response, "channel")
        valid = (isinstance(ts, str) and bool(ts.strip())
                 and (actual_channel is None or isinstance(actual_channel, str)))
        if not valid:
            with state.write_transaction():
                outbox.mark_unconfirmed(state.db, delivery_id, "missing_receipt", now)
                outbox.alert(state.db, task_id, delivery_id, "missing_receipt", now)
                if touch_message and task_id is not None:
                    state.db.execute("UPDATE slack_messages SET delivery='unconfirmed' WHERE task_id=?",
                                     (task_id,))
            print(f"Slack: {delivery.get('category', 'message')} delivery unconfirmed for task {task_id}.",
                  file=sys.stderr)
            return 1
        with state.write_transaction():
            outbox.mark_sent(state.db, delivery_id, ts, now)
            outbox.clear_channel_backoff(state.db, channel)
            if touch_message and task_id is not None and delivery_after is not None:
                state.db.execute("UPDATE slack_messages SET delivery=? WHERE task_id=?",
                                 (delivery_after, task_id))
        return 1

    def _detect_notices(self, state: State, now: float) -> None:
        """Queue one notice per stale worker generation / overdue task."""
        worker = service_state.worker_snapshot(state.db, now, role=state.role)
        generation = worker.get("generation")
        if not generation:
            return
        channel_slots = ",".join("?" for _ in self.config.channel_ids) or "NULL"
        if worker["status"] == "stale":
            active = state.db.execute(f"""SELECT m.task_id,m.channel,m.thread_ts
                FROM slack_messages m JOIN tasks t ON t.id=m.task_id
                WHERE m.app_id=? AND m.team_id=? AND m.user_id=? AND m.bot_id=?
                  AND (substr(m.channel,1,1)='D' OR m.channel IN ({channel_slots}))
                  AND t.status IN ('queued','running','awaiting_approval')
                ORDER BY m.task_id LIMIT 5""",
                                      (*self.binding, *self.config.channel_ids)).fetchall()
            for task in active:
                event_id = f"notice:worker:{generation}:{task['task_id']}"
                if state.db.execute("SELECT 1 FROM deliveries WHERE event_id=?",
                                    (event_id,)).fetchone():
                    continue
                text = (f"任务 #{task['task_id']} 仍在等待，但执行器心跳已过期"
                        f"（{_age_text(worker['heartbeat_age'])}）。请在主机检查 worker；"
                        f"可发送 状态 查看概况。")
                with state.write_transaction():
                    outbox.create_delivery(
                        state.db, task_id=None, event_id=event_id, binding=self.binding,
                        channel=task["channel"], thread_ts=task["thread_ts"],
                        category="notice", version=1, payload=text,
                        display_kind="notice", now=now)
        if worker["status"] == "running" and worker["overdue"] and worker["current_task"]:
            task_id = worker["current_task"]
            row = state.db.execute("""SELECT channel,thread_ts FROM slack_messages
                WHERE task_id=? AND app_id=? AND team_id=? AND user_id=? AND bot_id=?""",
                                   (task_id, *self.binding)).fetchone()
            if row is not None:
                event_id = f"notice:overdue:{generation}:{task_id}"
                if not state.db.execute("SELECT 1 FROM deliveries WHERE event_id=?",
                                        (event_id,)).fetchone():
                    text = (f"任务 #{task_id} 已超过执行截止点，心跳仍在但结果待核对；"
                            f"不会自动重放。可发送 状态 #{task_id} 查看。")
                    with state.write_transaction():
                        outbox.create_delivery(
                            state.db, task_id=None, event_id=event_id, binding=self.binding,
                            channel=row["channel"], thread_ts=row["thread_ts"],
                            category="notice", version=1, payload=text,
                            display_kind="notice", now=now)

    def _send_queries(self, state: State, web, now: float) -> float | None:
        rows = state.db.execute("""SELECT * FROM deliveries
            WHERE category IN ('query','notice') AND state='pending' AND not_before<=?
              AND app_id=? AND team_id=? AND user_id=? AND bot_id=?
            ORDER BY id LIMIT 10""", (now, *self.binding)).fetchall()
        wait = None
        for row in rows:
            delivery = dict(row)
            until = outbox.channel_until(state.db, delivery["channel"], now)
            if until > now:
                wait = min(wait or until - now, until - now)
                continue
            return self._post_delivery(state, web, delivery, delivery["payload"] or "",
                                       touch_message=False)
        return wait

    def _send_receipts(self, state: State, web, now: float) -> float | None:
        channel_slots = ",".join("?" for _ in self.config.channel_ids) or "NULL"
        rows = state.db.execute(f"""SELECT d.*,t.status AS task_status
            FROM deliveries d JOIN slack_messages m ON m.task_id=d.task_id
            JOIN tasks t ON t.id=d.task_id
            WHERE d.category='receipt' AND d.state='pending' AND d.not_before<=?
              AND d.app_id=? AND d.team_id=? AND d.user_id=? AND d.bot_id=?
              AND m.app_id=d.app_id AND m.team_id=d.team_id AND m.user_id=d.user_id
              AND m.bot_id=d.bot_id AND m.channel=d.channel
              AND (substr(m.channel,1,1)='D' OR m.channel IN ({channel_slots}))
            ORDER BY d.id LIMIT 10""", (now, *self.binding, *self.config.channel_ids)).fetchall()
        wait = None
        for row in rows:
            delivery = dict(row)
            until = outbox.channel_until(state.db, delivery["channel"], now)
            if until > now:
                wait = min(wait or until - now, until - now)
                continue
            terminal = delivery["task_status"] in ("succeeded", "failed", "cancelled", "interrupted",
                                                   "needs_input")
            if terminal:
                text = f"Task #{delivery['task_id']} · 已入队且已结束（{delivery['task_status']}）"
            else:
                text = f"Task #{delivery['task_id']} · 已入队（{delivery['task_status']}）\n已入队，等待执行。"
            return self._post_delivery(state, web, delivery, text, delivery_after="waiting")
        return wait

    def _send_progress(self, state: State, web, now: float) -> float | None:
        with state.write_transaction():
            state.db.execute("""UPDATE deliveries SET state='cancelled',reason='task_terminal',updated=?
                WHERE category='progress' AND state='pending' AND task_id IN
                (SELECT id FROM tasks WHERE status NOT IN ('running'))""", (now,))
        channel_slots = ",".join("?" for _ in self.config.channel_ids) or "NULL"
        running = state.db.execute(f"""SELECT m.task_id,m.channel,m.thread_ts,t.started
            FROM slack_messages m JOIN tasks t ON t.id=m.task_id
            WHERE m.app_id=? AND m.team_id=? AND m.user_id=? AND m.bot_id=?
              AND (substr(m.channel,1,1)='D' OR m.channel IN ({channel_slots}))
              AND t.status='running' AND t.started IS NOT NULL AND t.started<=?
            ORDER BY m.task_id""", (*self.binding, *self.config.channel_ids, now - 5)).fetchall()
        for task in running:
            receipt = outbox.receipt_row(state.db, task["task_id"])
            if receipt is not None and receipt["state"] != "sent":
                continue
            progress = state.db.execute("""SELECT progress FROM service_status
                WHERE role='worker' AND current_task=?""", (task["task_id"],)).fetchone()
            body = (progress["progress"] if progress and progress["progress"]
                    else "已开始执行，等待结果。")
            text = f"Task #{task['task_id']} · 执行中\n{body}"
            latest = state.db.execute("""SELECT * FROM deliveries WHERE task_id=?
                AND category='progress' ORDER BY version DESC, id DESC LIMIT 1""",
                                      (task["task_id"],)).fetchone()
            if latest is not None and latest["reason"] == text and latest["state"] != "cancelled":
                continue
            with state.write_transaction():
                state.db.execute("""UPDATE deliveries SET state='cancelled',reason='superseded',updated=?
                    WHERE task_id=? AND category='progress' AND state='pending'""",
                                 (now, task["task_id"]))
                version = (latest["version"] if latest is not None else 0) + 1
                outbox.create_delivery(
                    state.db, task_id=task["task_id"], event_id=None, binding=self.binding,
                    channel=task["channel"], thread_ts=task["thread_ts"],
                    category="progress", version=version, payload=text, reason=text,
                    display_kind="progress", now=now)
        rows = state.db.execute("""SELECT d.* FROM deliveries d JOIN tasks t ON t.id=d.task_id
            WHERE d.category='progress' AND d.state='pending' AND d.not_before<=?
              AND d.app_id=? AND d.team_id=? AND d.user_id=? AND d.bot_id=?
              AND t.status='running' ORDER BY d.id LIMIT 10""", (now, *self.binding)).fetchall()
        wait = None
        for row in rows:
            delivery = dict(row)
            until = outbox.channel_until(state.db, delivery["channel"], now)
            if until > now:
                wait = min(wait or until - now, until - now)
                continue
            return self._post_delivery(state, web, delivery, delivery["payload"] or "",
                                       touch_message=False)
        return wait

    def _ensure_terminal(self, state: State, now: float) -> None:
        channel_slots = ",".join("?" for _ in self.config.channel_ids) or "NULL"
        rows = state.db.execute(f"""SELECT m.task_id,m.channel,m.thread_ts,m.kind,t.status,t.result,
                   t.error_code,
                   COALESCE(b.browser_outcome, m.browser_outcome) AS browser_outcome,
                   COALESCE(b.browser_reason, m.browser_reason) AS browser_reason,
                   b.final_url,b.title,b.read_at,b.sources
            FROM slack_messages m JOIN tasks t ON t.id=m.task_id
            LEFT JOIN browser_tasks b ON b.task_id=m.task_id
            WHERE m.app_id=? AND m.team_id=? AND m.user_id=? AND m.bot_id=?
              AND (substr(m.channel,1,1)='D' OR m.channel IN ({channel_slots}))
              AND t.status NOT IN ('queued','running','awaiting_approval')
            ORDER BY m.task_id LIMIT 50""", (*self.binding, *self.config.channel_ids)).fetchall()
        for row in rows:
            record = dict(row)
            text, kind = _reply_meta(record, self.config.channel_results)
            digest = outbox.result_digest(record["result"] or "")
            latest = state.db.execute("""SELECT * FROM deliveries WHERE task_id=?
                AND category='terminal' ORDER BY version DESC, id DESC LIMIT 1""",
                                      (record["task_id"],)).fetchone()
            version = 1
            if latest is not None:
                if latest["state"] in ("pending", "sending", "failed", "unconfirmed", "cancelled"):
                    continue
                if latest["state"] == "sent" and latest["body_version"] == digest \
                        and latest["display_kind"] == kind:
                    continue
                version = latest["version"] + 1
            with state.write_transaction():
                outbox.create_delivery(
                    state.db, task_id=record["task_id"], event_id=None, binding=self.binding,
                    channel=record["channel"], thread_ts=record["thread_ts"],
                    category="terminal", version=version, display_kind=kind,
                    body_version=digest, reason=record["error_code"], payload=text, now=now)

    def _send_terminal(self, state: State, web, now: float) -> float | None:
        self._ensure_terminal(state, now)
        channel_slots = ",".join("?" for _ in self.config.channel_ids) or "NULL"
        rows = state.db.execute(f"""SELECT d.id,d.task_id,d.channel,d.thread_ts,d.state AS dstate,
                   d.display_kind,d.body_version,
                   (SELECT state FROM deliveries r WHERE r.task_id=d.task_id
                     AND r.category='receipt' ORDER BY id DESC LIMIT 1) AS receipt_state,
                   t.status,t.result,t.error_code,
                   m.kind,
                   COALESCE(b.browser_outcome, m.browser_outcome) AS browser_outcome,
                   COALESCE(b.browser_reason, m.browser_reason) AS browser_reason,
                   b.final_url,b.title,b.read_at,b.sources
            FROM deliveries d JOIN tasks t ON t.id=d.task_id
            JOIN slack_messages m ON m.task_id=d.task_id
            LEFT JOIN browser_tasks b ON b.task_id=d.task_id
            WHERE d.category='terminal' AND d.state='pending' AND d.not_before<=?
              AND d.app_id=? AND d.team_id=? AND d.user_id=? AND d.bot_id=?
              AND (substr(d.channel,1,1)='D' OR d.channel IN ({channel_slots}))
              AND (receipt_state IS NULL OR receipt_state IN
                   ('sent','failed','unconfirmed','cancelled'))
            ORDER BY d.id LIMIT 10""", (now, *self.binding, *self.config.channel_ids)).fetchall()
        wait = None
        for row in rows:
            delivery = dict(row)
            until = outbox.channel_until(state.db, delivery["channel"], now)
            if until > now:
                wait = min(wait or until - now, until - now)
                continue
            text = _reply(delivery, self.config.channel_results)
            if delivery["receipt_state"] in ("failed", "unconfirmed"):
                gap = (f"\n（回执缺口：任务 #{delivery['task_id']} 的入队回执未确认，"
                       f"可发送 状态 #{delivery['task_id']} 查询。）")
                if len(text) + len(gap) > 4000:
                    text = text[:4000 - len(gap)] + gap
                else:
                    text = text + gap
            return self._post_delivery(state, web, delivery, text, delivery_after="sent")
        return wait

    def _send_reconcile(self, state: State, web, now: float) -> float | None:
        channel_slots = ",".join("?" for _ in self.config.channel_ids) or "NULL"
        failed = state.db.execute(f"""SELECT d.task_id,d.channel,d.thread_ts
            FROM deliveries d JOIN slack_messages m ON m.task_id=d.task_id
            WHERE d.category='terminal' AND d.state IN ('failed','unconfirmed')
              AND d.app_id=? AND d.team_id=? AND d.user_id=? AND d.bot_id=?
              AND (substr(d.channel,1,1)='D' OR d.channel IN ({channel_slots}))
              AND NOT EXISTS (SELECT 1 FROM deliveries r WHERE r.task_id=d.task_id
                              AND r.category='reconcile')
            ORDER BY d.id LIMIT 10""", (*self.binding, *self.config.channel_ids)).fetchall()
        for row in failed:
            text = (f"任务 #{row['task_id']} 的终态投递未确认（阶段：终态）。"
                    f"不会自动重发正文；请发送 状态 #{row['task_id']} 核对。")
            with state.write_transaction():
                outbox.create_delivery(
                    state.db, task_id=row["task_id"], event_id=None, binding=self.binding,
                    channel=row["channel"], thread_ts=row["thread_ts"], category="reconcile",
                    version=1, payload=text, display_kind="reconcile", now=now)
        rows = state.db.execute("""SELECT * FROM deliveries WHERE category='reconcile'
            AND state='pending' AND not_before<=? AND app_id=? AND team_id=? AND user_id=?
            AND bot_id=? ORDER BY id LIMIT 10""", (now, *self.binding)).fetchall()
        wait = None
        for row in rows:
            delivery = dict(row)
            until = outbox.channel_until(state.db, delivery["channel"], now)
            if until > now:
                wait = min(wait or until - now, until - now)
                continue
            return self._post_delivery(state, web, delivery, delivery["payload"] or "",
                                       touch_message=False)
        return wait

    def deliver_one(self, state: State, web) -> float:
        """Send at most one pending message. No lock during network I/O."""
        self.check_binding()
        now = time.time()
        self._detect_notices(state, now)
        for step in (self._send_queries, self._send_receipts):
            result = step(state, web, now)
            if result is not None:
                return result
        approval_delay = self._deliver_approval(state, web)
        if approval_delay is not None:
            return approval_delay
        for step in (self._send_progress, self._send_terminal, self._send_reconcile):
            result = step(state, web, now)
            if result is not None:
                return result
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
            generation = service_state.new_generation()
            with state.write_transaction():
                service_state.record(state.db, "bridge", generation, pid=os.getpid(),
                                     connection="connecting")
            try:
                connected_once = {"value": False}
                client = SocketModeClient(
                    app_token=app_token, web_client=web, logger=logger,
                    concurrency=1, ping_interval=5, trace_enabled=False,
                    on_open_listeners=[],
                    on_error_listeners=[lambda ws, error: print(
                        "Slack socket error:", type(error).__name__, file=sys.stderr, flush=True)
                        if connected_once["value"] else None],
                )

                def socket_ready():
                    session = client.current_session
                    sock = session.sock if session is not None else None
                    return sock is not None and bool(sock.connected)
                with closing(client):
                    client.socket_mode_request_listeners.append(bridge.receive)
                    try:
                        client.connect()
                        deadline = time.monotonic() + 15
                        while not socket_ready():
                            if time.monotonic() >= deadline:
                                raise RuntimeError("WebSocket handshake failed")
                            time.sleep(0.1)
                    except Exception:
                        raise RuntimeError("Slack connection failed. Check Socket Mode, app token and network.") from None
                    connected_once["value"] = True
                    print("Slack bridge connected. Run the worker separately to execute tasks.", flush=True)
                    connected = True
                    with state.write_transaction():
                        service_state.set_connection(state.db, "bridge", generation, "connected")
                    while True:
                        if connected != socket_ready():
                            connected = not connected
                            with state.write_transaction():
                                service_state.set_connection(
                                    state.db, "bridge", generation,
                                    "connected" if connected else "disconnected")
                            print("Slack reconnected." if connected else "Slack disconnected. Waiting for SDK reconnect.",
                                  file=sys.stderr)
                        with state.write_transaction():
                            service_state.heartbeat(state.db, "bridge", generation)
                        if connected:
                            time.sleep(bridge.deliver_one(state, web))
                        else:
                            bridge.check_binding()
                            time.sleep(1)
            finally:
                with state.write_transaction():
                    service_state.mark_stopped(state.db, "bridge", generation)
