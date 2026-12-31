"""Offline Slack ingress, real queue and worker, and simulated Web API delivery."""

import importlib.util
import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vardnox import slack
from vardnox.core.gateway import cli
from vardnox.core.governance import read_config
from vardnox.core.state import State
from vardnox.editions import load_harness
from vardnox.home import initialize

CONFIG = """[slack]
enabled = true
app_id = "A1"
team_id = "T1"
user_id = "U1"
"""


def request(event_id="Ev123", **fields):
    payload = {
        "type": "event_callback", "team_id": "T1", "api_app_id": "A1", "event_id": event_id,
        "event": {"type": "message", "user": "U1", "channel": "D1", "channel_type": "im",
                  "ts": "100.001", "text": "核对目标", **fields},
    }
    return SimpleNamespace(type="events_api", envelope_id="envelope", payload=payload)


class SlackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "home"
        initialize(self.home)
        self.path = self.home / "config.toml"
        self.path.write_text("execution_enabled = false\n" + CONFIG)
        self.state = State(self.home)
        self.addCleanup(self.state.db.close)
        slack._prepare(self.state)
        self.config = slack.load_slack_config(read_config(self.home))
        self.bridge = slack.Bridge(self.home, self.config, "B1")
        self.socket = Mock()
        self.web = Mock()
        self.web.chat_postMessage.return_value = {"ok": True, "ts": "200.000001", "channel": "D1"}

    def call(self, *args):
        with redirect_stdout(io.StringIO()) as output:
            cli(load_harness, ["--home", str(self.home), *args])
        return output.getvalue().strip()

    def delivery(self):
        return json.loads(self.call("slack", "status"))[0]["delivery"]

    def test_initial_and_legacy_config_disabled_and_offline_status(self):
        home = self.home.parent / "fresh"
        initialize(home)
        self.assertIsNone(slack.load_slack_config(read_config(home)))
        self.assertIsNone(slack.load_slack_config({}))
        with self.assertRaisesRegex(ValueError, "disabled"):
            slack.run(home, "serve", "", "")
        with redirect_stdout(io.StringIO()) as out:
            slack.run(home, "status", "", "")
        self.assertEqual(json.loads(out.getvalue()), [])
        self.assertFalse((home / "runtime/slack.lock").exists())

    def test_invalid_config_and_missing_credentials_fail_closed(self):
        spec = read_config(self.home)["slack"]
        for bad in ([], {"enabled": 1}, {"enabled": True}, {**spec, "team_id": "*"},
                    {**spec, "app_id": ""}, {**spec, "user_id": ["U1"]}, {**spec, "token": "private"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                slack.load_slack_config({"slack": bad})
        with self.assertRaisesRegex(ValueError, "VARDNOX_SLACK_APP_TOKEN"):
            slack.run(self.home, "check", "", "")
        with patch.dict(sys.modules, {"slack_sdk.socket_mode.websocket_client": None}), self.assertRaisesRegex(RuntimeError, "extra"):
            slack.run(self.home, "serve", "xapp-test", "xoxb-test")

    def test_ignores_and_acknowledges_untrusted_or_non_text_events(self):
        cases = [request(**fields) for fields in (
            {"user": "U2"}, {"type": "reaction_added"}, {"channel_type": "channel"},
            {"channel_type": "mpim"}, {"channel": "C1"}, {"bot_id": "B1"}, {"bot_profile": {"id": "B"}},
            {"subtype": "message_changed"}, {"subtype": "message_deleted"}, {"edited": {"ts": "1.2"}},
            {"files": [{}]}, {"hidden": True}, {"text": " "}, {"text": 5}, {"ts": "bad"}, {"thread_ts": {}},
        )]
        for fields in ({"type": "other"}, {"api_app_id": "A2"}, {"team_id": "T2"},
                       {"event_id": ""}, {"is_ext_shared_channel": True}, {"event": None}):
            req = request()
            req.payload.update(fields)
            cases.append(req)
        cases.append(SimpleNamespace(type="interactive", envelope_id="other", payload={}))
        for req in cases:
            self.bridge.receive(self.socket, req)
        self.assertEqual(self.socket.send_socket_mode_response.call_count, len(cases))
        self.assertEqual(self.state.status(None), [])
        self.bridge.deliver_one(self.state, self.web)
        self.web.chat_postMessage.assert_not_called()

    def channel_bridge(self, results=False, ids='["C1"]'):
        self.path.write_text("execution_enabled = false\n" + CONFIG +
                             f"channel_ids = {ids}\nchannel_results = {str(results).lower()}\n")
        conf = slack.load_slack_config(read_config(self.home))
        return slack.Bridge(self.home, conf, "B1", bot_user_id="U9")

    def mention(self, event_id="EvCh1", **fields):
        return request(event_id, **{"type": "app_mention", "channel": "C1",
                                   "channel_type": None, "text": "<@U9> hello", **fields})

    def test_channel_mention_opt_in_owner_and_original_thread(self):
        self.bridge.receive(self.socket, self.mention())
        self.assertEqual(self.state.status(None), [])
        bridge = self.channel_bridge()
        req = self.mention(thread_ts="99.123", text="<@U9> <@U8> hello")
        bridge.receive(self.socket, req)
        self.assertEqual(self.state.status(1)["task"], "<@U8> hello")
        bridge.receive(self.socket, req)
        self.assertEqual(len(self.state.status(None)), 1)
        bridge.deliver_one(self.state, self.web)
        self.web.chat_postMessage.assert_called_once()
        self.assertEqual(self.web.chat_postMessage.call_args.kwargs["channel"], "C1")
        self.assertEqual(self.web.chat_postMessage.call_args.kwargs["thread_ts"], "99.123")
        self.assertEqual(self.delivery(), "waiting")

    def test_channel_mention_ignores_other_users_bots_channels_and_messages(self):
        bridge = self.channel_bridge()
        cases = [self.mention(**fields) for fields in (
            {"user": "U2"}, {"channel": "C2"}, {"channel": "D1"},
            {"text": "<@U8> hello"}, {"text": "<@U9>"},
            {"bot_id": "B2"}, {"bot_profile": {"id": "B2"}},
            {"edited": {"ts": "2.3"}}, {"subtype": "message_changed"},
            {"type": "message"}, {"channel_type": "mpim"}, {"channel_type": "im"},
        )]
        outside = self.mention()
        outside.payload["is_ext_shared_channel"] = True
        cases.append(outside)
        for r in cases:
            bridge.receive(self.socket, r)
        self.assertEqual(self.state.status(None), [])
        self.assertEqual(self.socket.send_socket_mode_response.call_count, len(cases))

    def test_channel_results_private_by_default_and_revoked_channel_not_delivered(self):
        bridge = self.channel_bridge()
        bridge.receive(self.socket, self.mention())
        self.state.claim(time.time())
        self.state.finish(1, "succeeded", result="SENSITIVE PERSONAL CONTEXT")
        bridge.deliver_one(self.state, self.web)
        bridge.deliver_one(self.state, self.web)
        self.assertNotIn("SENSITIVE", self.web.chat_postMessage.call_args.kwargs["text"])
        self.assertEqual(self.delivery(), "sent")
        bridge.receive(self.socket, self.mention("EvCh2"))
        self.state.cancel(2)
        self.path.write_text(CONFIG)
        before = self.web.chat_postMessage.call_count
        slack.Bridge(self.home, slack.load_slack_config(read_config(self.home)), "B1",
                     bot_user_id="U9").deliver_one(self.state, self.web)
        self.assertEqual(self.web.chat_postMessage.call_count, before)
        self.assertEqual(self.delivery(), "pending")

    def test_channel_results_explicit_opt_in_and_thread_reply(self):
        bridge = self.channel_bridge(results=True, ids='["G1"]')
        bridge.receive(self.socket, self.mention(channel="G1", thread_ts="98.001"))
        self.state.claim(time.time())
        self.state.finish(1, "succeeded", result="explicit channel result")
        bridge.deliver_one(self.state, self.web)
        bridge.deliver_one(self.state, self.web)
        self.assertEqual(self.web.chat_postMessage.call_args.kwargs["text"],
                         "Task #1 · succeeded\nexplicit channel result")
        self.assertEqual(self.web.chat_postMessage.call_args.kwargs["thread_ts"], "98.001")

    def test_channel_config_invalid_values_rejected(self):
        spec = read_config(self.home)["slack"]
        for extra in ({"channel_ids": ["D1"]}, {"channel_ids": "C1"},
                      {"channel_ids": ["C1", "C1"]}, {"channel_results": 1},
                      {"channel_results": True}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                slack.load_slack_config({"slack": {**spec, **extra}})

    def test_commit_before_ack_deduplicates_redelivery_after_restart(self):
        def check_ack(response):
            self.assertEqual(self.state.status(1)["task"], "核对目标")
            self.assertEqual(self.delivery(), "pending")
            raise OSError("private Slack details")

        self.socket.send_socket_mode_response.side_effect = check_ack
        with redirect_stderr(io.StringIO()) as errors:
            self.bridge.receive(self.socket, request())
        self.assertNotIn("private", errors.getvalue())
        self.assertIn("acknowledgement failed", errors.getvalue())
        self.socket.send_socket_mode_response.side_effect = None
        retry = request(text="different text")
        retry.envelope_id = "retry"
        slack.Bridge(self.home, self.config, "B1").receive(self.socket, retry)
        self.socket.send_socket_mode_response.assert_called_with({"envelope_id": "retry"})
        self.assertEqual(len(self.state.status(None)), 1)
        self.assertEqual(self.state.status(1)["task"], "核对目标")
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM call_attempts").fetchone()[0], 0)

    def test_mapping_write_failure_rolls_back_task_without_ack(self):
        self.state.db.execute("""CREATE TRIGGER fail BEFORE INSERT ON slack_messages
            BEGIN SELECT raise(ABORT, 'private text'); END""")
        with redirect_stderr(io.StringIO()) as errors:
            self.bridge.receive(self.socket, request())
        self.assertNotIn("private text", errors.getvalue())
        self.socket.send_socket_mode_response.assert_not_called()
        self.assertEqual(self.state.status(None), [])
        self.state.db.execute("DROP TRIGGER fail")
        self.bridge.receive(self.socket, request())
        self.assertEqual(len(self.state.status(None)), 1)

    def test_worker_and_budget_threaded_result_and_token_isolation(self):
        stub = self.home.parent / "codex"
        stub.write_text(f"""#!{sys.executable}
import os, sys
from pathlib import Path
assert not any(k.startswith('VARDNOX_SLACK_') for k in os.environ)
args = sys.argv[1:]
if args == ['--version']:
    print('codex-cli offline')
elif args == ['exec', '--help']:
    print('--sandbox --ephemeral --skip-git-repo-check --output-last-message')
else:
    prompt = sys.stdin.buffer.read().decode()
    assert '核对目标' in prompt and 'private-token' not in prompt
    Path(args[args.index('--output-last-message') + 1]).write_text('结果 <@U2> <!here>')
""", encoding="utf-8")
        stub.chmod(0o700)
        self.bridge.receive(self.socket, request(thread_ts="90.123"))
        self.bridge.deliver_one(self.state, self.web)
        self.assertEqual(self.delivery(), "waiting")
        self.bridge.deliver_one(self.state, self.web)
        self.web.chat_postMessage.assert_called_once()
        self.assertIn("queued", self.web.chat_postMessage.call_args.kwargs["text"])
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.call("work", "--execute", "--once")
        self.path.write_text(f"""execution_enabled = true
timeout_seconds = 5
[harness]
name = "codex"
executable = "{stub}"
[policy]
daily_call_limit = 1
""" + CONFIG)
        with patch.dict(os.environ, VARDNOX_SLACK_APP_TOKEN="private-token",
                        VARDNOX_SLACK_BOT_TOKEN="private-token"):
            self.call("work", "--execute", "--once")
        self.assertEqual(self.state.status(1)["status"], "succeeded")
        self.bridge.receive(self.socket, request("Ev2", text="second"))
        self.assertIn("daily_budget", self.call("work", "--execute", "--once"))
        self.assertEqual(self.state.status(2)["status"], "queued")
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM call_attempts").fetchone()[0], 1)
        restarted = slack.Bridge(self.home, self.config, "B1")
        restarted.deliver_one(self.state, self.web)
        self.assertEqual(self.web.chat_postMessage.call_args.kwargs["text"],
                         "Task #2 · 已入队（queued）\n已入队，等待执行。")
        self.assertEqual(self.web.chat_postMessage.call_args.kwargs["thread_ts"], "100.001")
        restarted.deliver_one(self.state, self.web)
        self.web.chat_postMessage.assert_called_with(
            channel="D1", thread_ts="90.123", text="Task #1 · succeeded\n结果 <@U2> <!here>",
            mrkdwn=False, parse="none", unfurl_links=False, unfurl_media=False)
        restarted.deliver_one(self.state, self.web)
        self.assertEqual(self.web.chat_postMessage.call_count, 3)
        self.assertEqual(json.loads(self.call("slack", "status"))[1]["delivery"], "sent")

    def test_only_bound_slack_jobs_can_be_delivered_and_config_change_stops_io(self):
        self.state.enqueue("private local task", 0)
        self.state.cancel(1)
        self.bridge.receive(self.socket, request())
        self.state.cancel(2)
        slack.Bridge(self.home, self.config, "B2").deliver_one(self.state, self.web)
        for old, new in (("U1", "U2"), ("A1", "A2"), ("T1", "T2")):
            self.path.write_text(CONFIG.replace(old, new))
            changed = slack.load_slack_config(read_config(self.home))
            slack.Bridge(self.home, changed, "B1").deliver_one(self.state, self.web)
        self.path.write_text("[slack]\nenabled = false\n")
        with self.assertRaisesRegex(RuntimeError, "changed"):
            self.bridge.deliver_one(self.state, self.web)
        with redirect_stderr(io.StringIO()):
            self.bridge.receive(self.socket, request("Ev3"))
        self.assertEqual(len(self.state.status(None)), 2)
        self.web.chat_postMessage.assert_not_called()
        self.path.write_text(CONFIG)
        self.bridge.deliver_one(self.state, self.web)
        self.bridge.deliver_one(self.state, self.web)
        self.assertEqual(self.web.chat_postMessage.call_count, 2)
        self.assertEqual(self.web.chat_postMessage.call_args.kwargs["text"], "Task #2 · cancelled")

    def test_failure_diagnostics_stay_local_and_long_reply_is_bounded(self):
        for i, status in enumerate(("failed", "interrupted", "succeeded"), 1):
            self.bridge.receive(self.socket, request(f"Ev{i}"))
            self.state.claim(time.time())
            self.state.finish(i, status, error="secret details", result="x" * 5000)
            self.bridge.deliver_one(self.state, self.web)
            self.bridge.deliver_one(self.state, self.web)
            text = self.web.chat_postMessage.call_args.kwargs["text"]
            self.assertIn(status, text)
            self.assertNotIn("secret", text)
            if status != "succeeded":
                self.assertNotIn("xxx", text)
            else:
                self.assertEqual(len(text), 4000)
                self.assertIn("vardnox status 3", text)
                self.assertEqual(len(self.state.status(3)["result"]), 5000)

    def test_429_honors_delay_and_uncertain_delivery_never_replays(self):
        self.bridge.receive(self.socket, request())
        self.state.cancel(1)
        limited = RuntimeError("private")
        limited.response = SimpleNamespace(status_code=429, headers={"Retry-After": "12"})
        self.web.chat_postMessage.side_effect = limited
        self.assertEqual(self.bridge.deliver_one(self.state, self.web), 12)
        self.assertEqual(self.delivery(), "pending")
        # The 429 reschedules the receipt; nothing is sent before the delay.
        self.bridge.deliver_one(self.state, self.web)
        self.assertEqual(self.web.chat_postMessage.call_count, 1)
        self.state.db.execute("UPDATE deliveries SET not_before=0 WHERE category='receipt'")
        self.state.db.execute("DELETE FROM delivery_channels")
        self.web.chat_postMessage.side_effect = TimeoutError("private")
        with redirect_stderr(io.StringIO()) as errors:
            self.bridge.deliver_one(self.state, self.web)
        self.assertNotIn("private", errors.getvalue())
        self.assertEqual(self.delivery(), "unconfirmed")
        self.web.chat_postMessage.reset_mock()
        self.web.chat_postMessage.side_effect = None
        slack._prepare(self.state)
        # The uncertain receipt is never resent; the terminal reply still goes
        # out once and explicitly notes the receipt gap.
        self.bridge.deliver_one(self.state, self.web)
        self.web.chat_postMessage.assert_called_once()
        text = self.web.chat_postMessage.call_args.kwargs["text"]
        self.assertIn("回执缺口", text)
        self.assertEqual(self.delivery(), "sent")
        self.bridge.deliver_one(self.state, self.web)
        self.assertEqual(self.web.chat_postMessage.call_count, 1)
        self.assertEqual(self.state.status(1)["status"], "cancelled")

    def test_crash_during_send_is_not_replayed(self):
        self.bridge.receive(self.socket, request())
        self.state.cancel(1)
        self.web.chat_postMessage.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.bridge.deliver_one(self.state, self.web)
        self.assertEqual(self.delivery(), "sending")
        slack._prepare(self.state)
        self.web.chat_postMessage.side_effect = None
        self.bridge.deliver_one(self.state, self.web)
        self.assertEqual(self.delivery(), "sent")
        # One crashed receipt attempt, then the terminal reply; never a resend
        # of the uncertain receipt itself.
        self.assertEqual(self.web.chat_postMessage.call_count, 2)
        self.assertIn("回执缺口", self.web.chat_postMessage.call_args.kwargs["text"])

    @unittest.skipUnless(importlib.util.find_spec("slack_sdk") and importlib.util.find_spec("websocket"), "optional Slack extra not installed")
    def test_real_sdk_offline_event_ack_and_web_request(self):
        from slack_sdk.socket_mode.websocket_client import SocketModeClient
        from slack_sdk.web import WebClient

        posts = []

        def transport(*, url, args):
            method = url.rsplit("/", 1)[1]
            token = "xapp-test" if method == "apps.connections.open" else "xoxb-test"
            self.assertEqual(args["headers"]["Authorization"], "Bearer " + token)
            body = {"ok": True}
            if method == "auth.test":
                body.update(team_id="T1", bot_id="B1", user_id="U2")
            elif method == "apps.connections.open":
                body["url"] = "wss://example.invalid/secret"
            elif method == "chat.postMessage":
                posts.append(args["json"])
                body.update(ts="200.000001", channel=args["json"]["channel"])
            else:
                self.fail(method)
            return {"status": 200, "headers": {}, "parsed_body": body}

        def connect(client):
            self.assertEqual(client.issue_new_wss_url(), "wss://example.invalid/secret")
            client.current_session = Mock(sock=SimpleNamespace(connected=True))
            for listener in client.on_open_listeners:
                listener(client.current_session)
            msg = vars(request())
            client.message_workers.submit(client.run_message_listeners, msg, json.dumps(msg)).result(3)

        self.enterContext(patch.object(WebClient, "_perform_urllib_http_request", side_effect=transport))
        self.enterContext(patch.object(SocketModeClient, "connect", connect))
        self.enterContext(patch.object(SocketModeClient, "_run_current_session"))
        send = self.enterContext(patch.object(SocketModeClient, "send_message"))
        self.enterContext(patch.object(slack, "time", SimpleNamespace(
            time=time.time, monotonic=time.monotonic, sleep=Mock(side_effect=KeyboardInterrupt))))
        env = dict(VARDNOX_SLACK_APP_TOKEN="xapp-test", VARDNOX_SLACK_BOT_TOKEN="xoxb-test")
        with patch.dict(os.environ, **env):
            result = self.call("slack", "check")
        self.assertIn("DM delivery not tested", result)
        self.assertNotIn("secret", result)
        self.assertEqual(posts, [])
        with patch.dict(os.environ, **env), self.assertRaises(KeyboardInterrupt):
            self.call("slack", "serve")
        send.assert_called_once()
        self.assertEqual(json.loads(send.call_args.args[0]), {"envelope_id": "envelope"})
        self.assertEqual(self.state.status(1)["task"], "核对目标")
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["channel"], "D1")
        self.assertFalse(posts[0]["mrkdwn"])
        self.assertEqual(self.delivery(), "waiting")

    @unittest.skipUnless(importlib.util.find_spec("slack_sdk") and importlib.util.find_spec("websocket"), "optional Slack extra not installed")
    def test_real_sdk_rejects_bad_auth_wrong_workspace_and_inactive_socket(self):
        from slack_sdk.socket_mode.websocket_client import SocketModeClient
        from slack_sdk.web import WebClient

        def serve():
            slack.run(self.home, "serve", "xapp-test", "xoxb-test")

        with patch.object(WebClient, "auth_test", side_effect=OSError("secret")):
            with self.assertRaisesRegex(RuntimeError, "auth.test") as failure:
                serve()
            self.assertNotIn("secret", str(failure.exception))
        with patch.object(WebClient, "auth_test", return_value={"team_id": "T2", "bot_id": "B1"}):
            with self.assertRaisesRegex(ValueError, "workspace"):
                serve()
        identity = {"team_id": "T1", "user_id": "U2", "bot_id": "B1"}
        # A return from connect() alone does not imply the asynchronous handshake opened.
        clock = Mock(side_effect=[0, 0, 15])
        sleep = Mock()
        with (patch.object(WebClient, "auth_test", return_value=identity),
              patch.object(SocketModeClient, "connect"),
              patch.object(slack, "time", SimpleNamespace(time=time.time, monotonic=clock, sleep=sleep))):
            with self.assertRaisesRegex(RuntimeError, "connection failed"):
                serve()
        sleep.assert_called_once_with(0.1)

        # The SDK may have a socket object before/after a valid connection;
        # an open callback does not override the actual disconnected state.
        def disconnected(client):
            client.current_session = Mock(sock=SimpleNamespace(connected=False))
            for listener in client.on_open_listeners:
                listener(client.current_session)

        with (patch.object(WebClient, "auth_test", return_value=identity),
              patch.object(SocketModeClient, "_run_current_session"),
              patch.object(SocketModeClient, "connect", disconnected),
              patch.object(slack, "time", SimpleNamespace(
                  time=time.time, monotonic=Mock(side_effect=[0, 15]), sleep=Mock()))):
            with self.assertRaisesRegex(RuntimeError, "connection failed"):
                serve()
        self.assertEqual(self.state.status(None), [])

    @unittest.skipUnless(importlib.util.find_spec("slack_sdk") and importlib.util.find_spec("websocket"), "optional Slack extra not installed")
    def test_real_sdk_disconnection_reconnect_and_sanitized_error(self):
        from slack_sdk.socket_mode.websocket_client import SocketModeClient
        from slack_sdk.web import WebClient

        identity = {"team_id": "T1", "user_id": "U2", "bot_id": "B1"}
        sock = SimpleNamespace(connected=True)
        events = []
        clients = []

        def connect(client):
            self.assertEqual(client.ping_interval, 5)
            client.current_session = Mock(sock=sock)
            for listener in client.on_open_listeners:
                listener(client.current_session)
            clients.append(client)

        def deliver(*args):
            events.append("deliver")
            if events.count("deliver") == 1:
                for listener in clients[0].on_error_listeners:
                    listener(clients[0].current_session, OSError("sensitive socket URL"))
                sock.connected = False
                return 0
            raise KeyboardInterrupt

        def sleep(seconds):
            if seconds == 1:
                events.append("wait")
                sock.connected = True

        with (patch.object(WebClient, "auth_test", return_value=identity),
              patch.object(SocketModeClient, "_run_current_session"),
              patch.object(SocketModeClient, "connect", connect),
              patch.object(slack.Bridge, "deliver_one", side_effect=deliver),
              patch.object(slack.Bridge, "check_binding", side_effect=lambda: events.append("binding")),
              patch.object(slack, "time", SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=sleep)),
              redirect_stdout(io.StringIO()),
              redirect_stderr(io.StringIO()) as err,
              self.assertRaises(KeyboardInterrupt)):
            slack.run(self.home, "serve", "xapp-test", "xoxb-test")
        self.assertEqual(events, ["deliver", "binding", "wait", "deliver"])
        self.assertIn("Slack disconnected.", err.getvalue())
        self.assertIn("Slack reconnected.", err.getvalue())
        self.assertIn("OSError", err.getvalue())
        self.assertNotIn("sensitive socket URL", err.getvalue())
