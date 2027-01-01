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
from .core.governance import read_config
from .dot import store as dot_store
from .core.state import State

@dataclass(frozen=True)
class SlackConfig:
    app_id: str
    team_id: str
    user_id: str
    channel_ids: tuple[str, ...] = ()
    channel_results: bool = False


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
    if state.db.execute("PRAGMA user_version").fetchone()[0] == 8:
        # Only recover sends owned by this bridge. Migrated v7 deliveries
        # are immutable evidence, including sends with an unknown outcome.
        state.db.execute("""UPDATE deliveries SET state='unconfirmed',updated=?
            WHERE state='sending' AND category='dot'
            AND id IN (SELECT delivery_id FROM dot_delivery_owners)""", (time.time(),))
        return
    state.db.execute("UPDATE slack_messages SET delivery='unconfirmed' WHERE delivery='sending'")
    if state.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deliveries'").fetchone():
        state.db.execute("""UPDATE deliveries SET state='unconfirmed',updated=?
            WHERE state='sending'""", (time.time(),))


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


def __getattr__(name):
    # Keep historical Python imports available only with the compatibility package.
    if name.startswith("__"):
        raise AttributeError(name)
    from . import slack_legacy
    return getattr(slack_legacy, name)


class Bridge:
    dot = True

    def __new__(cls, home, *args, **kwargs):
        if cls is Bridge and not dot_store.enabled(read_config(home)):
            from .slack_legacy import LegacyBridge
            cls = LegacyBridge
        return super().__new__(cls)

    def __init__(self, home: Path, config: SlackConfig, bot_id: str, bot_user_id: str | None = None):
        self.home = home
        self.config = config
        self.bot_user_id = bot_user_id
        self.binding = (config.app_id, config.team_id, config.user_id, bot_id)

    def check_binding(self) -> None:
        config = read_config(self.home)
        if load_slack_config(config) != self.config or dot_store.enabled(config) != self.dot:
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

    def _route(self, state: State, event_id: str, event: dict) -> None:
        return self._dispatch_route(state, event_id, event)

    def _dispatch_route(self, state: State, event_id: str, event: dict) -> None:
        channel = event.get("channel", "")
        if not channel.startswith("D") or event.get("user") != self.config.user_id:
            return
        owner = dot_store.owner_key(self.binding, channel)
        root = event.get("thread_ts")
        scope = "thread:" + root if root and root != event["ts"] else "main"
        dot_store.ingest(self.home, state, owner, scope, event_id, event["text"],
                         channel=channel, thread_ts=root or event["ts"])
        return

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
            if delivery.get("category") == "dot":
                if (dot_store.binding_for(delivery["owner"]) != (self.binding, channel)
                        or not dot_store.authorised(self.home, delivery["owner"])):
                    outbox.cancel(state.db, delivery_id, "permission_changed", now)
                    return 1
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
        if delivery.get("category") == "dot":
            valid = (valid and _response_field(response, "ok") is True
                     and actual_channel == channel)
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
            kind = None
            if delivery.get("category") == "dot":
                message = _response_field(response, "message")
                actual_text = message.get("text") if isinstance(message, dict) else None
                metadata = _response_field(response, "response_metadata")
                warnings = metadata.get("warnings", []) if isinstance(metadata, dict) else []
                if isinstance(actual_text, str) and actual_text != text:
                    kind = "partial"
                    state.db.execute("UPDATE deliveries SET payload=? WHERE id=?", (actual_text, delivery_id))
                    state.db.execute("UPDATE dot_inbox SET response=? WHERE delivery_id=?", (actual_text, delivery_id))
                if any("truncat" in str(w) for w in warnings):
                    kind = "partial"
            outbox.mark_sent(state.db, delivery_id, ts, now, display_kind=kind)
            outbox.clear_channel_backoff(state.db, channel)
            if touch_message and task_id is not None and delivery_after is not None:
                state.db.execute("UPDATE slack_messages SET delivery=? WHERE task_id=?",
                                 (delivery_after, task_id))
        return 1

    def deliver_one(self, state: State, web) -> float:
        return self._dispatch_delivery(state, web)

    def _dispatch_delivery(self, state: State, web) -> float:
        """Send at most one pending message. No lock during network I/O."""
        self.check_binding()
        now = time.time()
        # A new entrance must not replay historical business deliveries.
        rows = state.db.execute("""SELECT d.*,i.owner FROM deliveries d
            JOIN dot_delivery_owners i ON i.delivery_id=d.id
            WHERE d.category='dot' AND d.state='pending' AND d.not_before<=?
            AND d.app_id=? AND d.team_id=? AND d.user_id=? AND d.bot_id=?
            AND (d.task_id IS NULL OR NOT EXISTS (
                SELECT 1 FROM deliveries earlier WHERE earlier.category='dot'
                AND earlier.task_id=d.task_id AND earlier.id<d.id
                AND earlier.state IN ('pending','sending','unconfirmed')))
            ORDER BY d.id LIMIT 10""", (now, *self.binding)).fetchall()
        for row in rows:
            if (dot_store.binding_for(row["owner"]) != (self.binding, row["channel"])
                    or not dot_store.authorised(self.home, row["owner"])):
                continue
            until = outbox.channel_until(state.db, row["channel"], now)
            if until > now:
                continue
            return self._post_delivery(state, web, dict(row), row["payload"],
                                       touch_message=False)
        return 1


def run(home: Path, action: str, app_token: str, bot_token: str) -> None:
    if action == "status":
        from .slack_legacy import _status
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
