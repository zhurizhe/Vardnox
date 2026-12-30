"""Build bounded conversation context from locally confirmed Slack turns.

Only user-visible, successfully delivered question/answer pairs are included.
Errors, receipts, approval messages, control commands and internal records are
never part of the model context. Public web follow-ups receive only earlier
web results and their sources, never private chat, profile or memory.
"""

from dataclasses import dataclass
import hashlib
import json
import sqlite3


@dataclass(frozen=True)
class ConversationConfig:
    max_turns: int = 12
    max_chars: int = 8000


def load_conversation_config(config: dict) -> ConversationConfig:
    spec = config.get("conversation", {})
    if not isinstance(spec, dict) or spec.keys() - {"max_turns", "max_chars"}:
        raise ValueError("Expected [conversation] with max_turns and max_chars")
    turns = spec.get("max_turns", 12)
    chars = spec.get("max_chars", 8000)
    if type(turns) is not int or not 1 <= turns <= 50:
        raise ValueError("conversation.max_turns must be an integer from 1 to 50")
    if type(chars) is not int or not 500 <= chars <= 50000:
        raise ValueError("conversation.max_chars must be an integer from 500 to 50000")
    return ConversationConfig(turns, chars)


def _has_table(db, name: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                      (name,)).fetchone() is not None


def _columns(db, table: str) -> set[str]:
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def _provenance(row, browser) -> str:
    if not browser:
        return ""
    raw = row["sources"] if "sources" in row.keys() else None
    items = []
    if raw:
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            parsed = []
        if isinstance(parsed, list):
            items = [item for item in parsed if isinstance(item, dict) and item.get("url")]
    if items:
        # Every verified source of that turn, in reading order, with title and
        # reading time; a model answer that omits URLs cannot hide them.
        return "\n".join(
            f"来源 {item['url']} ｜ 标题 {item.get('title') or '（无标题）'} ｜ "
            f"读取于 {item.get('read_at') or ''} UTC" for item in items)
    parts = []
    if row["final_url"]:
        parts.append(f"来源 {row['final_url']}")
    if row["title"]:
        parts.append(f"标题 {row['title']}")
    if row["read_at"]:
        parts.append(f"读取于 {row['read_at']} UTC")
    return " ｜ ".join(parts)


def build_history(state, task_id: int, *, public_only: bool = False,
                  config: ConversationConfig | None = None,
                  channel_results: bool = False) -> str:
    """Return the prompt-ready history for one task (empty when unavailable)."""
    config = config or ConversationConfig()
    db = state.db
    if not _has_table(db, "slack_messages"):
        return ""
    message_columns = _columns(db, "slack_messages")
    required = {"conv_key", "branch_id", "event_ts", "kind"}
    if not required <= message_columns:
        return ""  # Legacy home: no conversation metadata, keep old single-turn behaviour.
    browser_table = _has_table(db, "browser_tasks")
    browser_columns = _columns(db, "browser_tasks") if browser_table else set()
    try:
        current = db.execute("""SELECT m.conv_key,m.branch_id,m.parent_conv_key,m.parent_branch_id,
                   m.root_ts,m.event_ts,m.kind FROM slack_messages m WHERE m.task_id=?""",
                             (task_id,)).fetchone()
    except sqlite3.OperationalError:
        return ""
    if current is None or not current["conv_key"]:
        return ""

    browser_select = ""
    join = ""
    if browser_table:
        join = "LEFT JOIN browser_tasks b ON b.task_id=m.task_id"
        browser_select = ",b.final_url,b.title,b.read_at" + (
            ",b.sources" if "sources" in browser_columns else ",NULL AS sources")
    else:
        browser_select = ",NULL AS final_url,NULL AS title,NULL AS read_at,NULL AS sources"

    def fetch(conv_key, branch_id, max_ts=None):
        sql = f"""SELECT m.task_id,m.event_ts,m.kind,m.delivery,m.conv_key,m.branch_id,m.channel,
                         t.task,t.status,t.result{browser_select} 
                  FROM slack_messages m JOIN tasks t ON t.id=m.task_id
                  {join}
                  WHERE m.conv_key=? AND m.branch_id=? AND m.task_id<>?
                    AND m.kind IN ('chat','browser')
                    AND t.status='succeeded' AND t.result IS NOT NULL"""
        params = [conv_key, branch_id, task_id]
        if max_ts is not None:
            sql += " AND CAST(m.event_ts AS REAL)<=CAST(? AS REAL)"
            params.append(max_ts)
        sql += " ORDER BY m.task_id"
        return db.execute(sql, params).fetchall()

    rows = []
    if current["parent_conv_key"] and current["parent_branch_id"]:
        rows.extend(fetch(current["parent_conv_key"], current["parent_branch_id"], current["root_ts"]))
    rows.extend(fetch(current["conv_key"], current["branch_id"]))
    # De-duplicate by task_id while preserving order.
    seen = set()
    ordered = []
    for row in rows:
        if row["task_id"] not in seen:
            seen.add(row["task_id"])
            ordered.append(row)
    if not channel_results:
        # Channel replies with channel_results disabled only carry a status
        # line; their locally retained answer was never shown to the user and
        # must not enter later model context.
        ordered = [row for row in ordered if row["channel"].startswith("D")]
    if public_only:
        ordered = [row for row in ordered if row["kind"] == "browser"]

    # A successful turn is usable only when its complete body was actually
    # displayed and confirmed. Status-only, truncated, unconfirmed or legacy
    # turns are omitted as a whole and reported as a gap.
    deliveries = _has_table(db, "deliveries")
    gap_count = 0
    delivered = []
    for row in ordered:
        confirmed = row["delivery"] == "sent"
        if confirmed and deliveries:
            try:
                terminal = db.execute("""SELECT state,display_kind,body_version FROM deliveries
                    WHERE task_id=? AND category='terminal' ORDER BY version DESC, id DESC
                    LIMIT 1""", (row["task_id"],)).fetchone()
            except sqlite3.OperationalError:
                terminal = None
            if terminal is not None:
                digest = hashlib.sha256((row["result"] or "").encode("utf-8")).hexdigest()[:16]
                confirmed = (terminal["state"] == "sent"
                             and terminal["display_kind"] == "full"
                             and terminal["body_version"] == digest)
        if confirmed:
            delivered.append(row)
        else:
            gap_count += 1

    blocks = []
    for row in delivered:
        prov = _provenance(row, row["kind"] == "browser") if "final_url" in row.keys() else ""
        assistant = row["result"] or ""
        if prov:
            assistant = f"{assistant}\n{prov}"
        blocks.append(f"[第 {row['task_id']} 轮]\n用户：{row['task']}\n助手：{assistant}")

    # Keep the most recent complete turns within both limits, marking truncation.
    kept = []
    used = 0
    for block in reversed(blocks):
        if len(kept) >= config.max_turns:
            break
        extra = len(block) + (2 if kept else 0)
        if used + extra > config.max_chars:
            break
        kept.append(block)
        used += extra
    kept.reverse()
    omitted = len(blocks) - len(kept)
    lines = []
    if omitted:
        lines.append(f"（较早的 {omitted} 轮对话已省略）")
    if gap_count:
        lines.append(f"（注意：有 {gap_count} 条较早回复的投递状态不确定，上下文可能不完整。）")
    lines.extend(kept)
    return "\n\n".join(lines)
