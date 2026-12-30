"""Local acceptance fixtures. Use the real bridge, queue, scheduler and SQLite."""
import io
import json
import os
import sqlite3
import tempfile
import tomllib
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vardnox import slack
from vardnox.core.errors import TaskFailure
from vardnox.core.gateway import cli
from vardnox.core.scheduler import work
from vardnox.core.state import State
from vardnox.home import initialize


class Instance:
    """One private home per variation. No external credentials or paid services."""

    def __init__(self, test, aliases="A", *, web=False, budget=10, limits="",
                 options=None, sdk=False, channel_results=True):
        self.home = Path(test.enterContext(tempfile.TemporaryDirectory())).resolve() / "home"
        initialize(self.home)
        self.config = self.home / "config.toml"
        self.clock = test.enterContext(patch("time.time", return_value=1800000000.0))
        self.options = options or {}
        self.sdk = sdk
        self.posts = []
        self.calls = []
        self.responses = []
        self.events = 0
        self.socket = Mock()
        self.harness = Mock()
        self.harness.check.return_value = "offline"
        self.harness.run.side_effect = self.invoke
        self.answer = lambda prompt, task: "OK"
        self.db_path = self.home / "tasks/state.sqlite3"
        lines = [
            'execution_enabled = true', 'timeout_seconds = 900',
            '[slack]', 'enabled = true', 'team_id = "T1"', 'app_id = "A1"',
            'user_id = "U1"', 'channel_ids = ["C1", "C2"]',
            f'channel_results = {json.dumps(channel_results)}',
            '[policy]', f'daily_call_limit = {budget}', limits,
        ]
        if web:
            lines += ['[browser]', 'enabled = true', 'mode = "public_web"',
                      'command = "/usr/bin/false"', 'search_url = "https://s.example/?q={query}"']
        env = {}
        for alias in aliases:
            values = dict(alias=alias, model=f"model-{alias}", provider=f"provider{alias}",
                          credential=f"VNX_TEST_KEY_{alias}",
                          permission="paid" if alias in ("P", "Q") else "auto")
            values.update(self.options.get(alias, {}))
            env[f"VNX_TEST_KEY_{alias}"] = f"synthetic-value-{alias}"
            lines.append("[[models.candidates]]")
            lines.extend(f"{k} = {json.dumps(v)}" for k, v in values.items() if v is not None)
            lines += [f"[providers.provider{alias}]", 'base_url = "http://127.0.0.1:1/v1"']
        test.enterContext(patch.dict(os.environ, env))
        self.config.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.state = None
        self.restart()
        test.addCleanup(lambda: self.state.db.close())

    def restart(self, bot="B1"):
        if self.state is not None:
            self.state.db.close()
        self.state = State(self.home)
        slack._prepare(self.state)
        self.binding = slack.load_slack_config(tomllib.loads(self.config.read_text()))
        self.bridge = slack.Bridge(self.home, self.binding, bot, bot_user_id="UBOT")

    def replace(self, old, new):
        src = self.config.read_text()
        if src.count(old) != 1:
            raise AssertionError(f"Expected exactly one {old!r}")
        self.config.write_text(src.replace(old, new))

    def rows(self, sql, args=()):
        # A fresh reader cannot see an uncommitted reservation on the worker's connection.
        with closing(sqlite3.connect(self.db_path)) as db:
            return db.execute(sql, args).fetchall()

    def send(self, text, *, channel="D1", thread=None, event_id=None, envelope=None,
             expect_ack=True, mention=True, **changes):
        self.events += 1
        self.clock.return_value += 0.01
        dm = channel.startswith("D")
        event = dict(type="message" if dm else "app_mention", channel=channel,
                     channel_type="im" if dm else "channel", user=self.binding.user_id,
                     ts=f"100.{self.events:06}", text=text if dm or not mention else "<@UBOT> " + text)
        if thread:
            event["thread_ts"] = thread
        event.update(changes)
        payload = dict(type="event_callback", team_id=self.binding.team_id,
                       api_app_id=self.binding.app_id, event_id=event_id or f"Ev{self.events}",
                       event=event)
        payload.update(envelope or {})
        params = dict(type="events_api", envelope_id=f"e{self.events}", payload=payload)
        if self.sdk:
            from slack_sdk.socket_mode.request import SocketModeRequest
            request = SocketModeRequest(**params)
        else:
            request = SimpleNamespace(**params)
        before = self.socket.send_socket_mode_response.call_count
        self.bridge.receive(self.socket, request)
        if self.socket.send_socket_mode_response.call_count != before + int(expect_ack):
            raise AssertionError("Unexpected Slack acknowledgement count")
        return event["ts"]

    def chat_postMessage(self, **message):
        self.posts.append(message)
        data = dict(ok=True, ts=f"200.{len(self.posts):06}",
                    channel="D9" if message["channel"].startswith("U") else message["channel"])
        if self.sdk:
            from slack_sdk.web.slack_response import SlackResponse
            return SlackResponse(client=None, http_verb="POST", api_url="mock",
                                 req_args={}, data=data, headers={}, status_code=200)
        return data

    def deliver(self, count=10):
        # Process pending outbox rows (including uncertain sends that do not
        # add a post). Ten rounds cover receipt, progress, terminal, reconcile.
        for _ in range(count):
            self.bridge.deliver_one(self.state, self)

    def invoke(self, prompt, workspace, timeout, *, candidate=None, browser_task=None, **kwargs):
        alias = candidate.alias if candidate else "default"
        self.calls.append((alias, prompt, timeout))
        response = self.responses.pop(0) if self.responses else None
        if callable(response):
            response = response()
        if isinstance(response, Exception):
            raise response
        return response if response is not None else self.answer(prompt, browser_task)

    def tick(self, *responses):
        self.responses.extend(responses)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            work(self.home, self.state, lambda config: self.harness, once=True)

    def turn(self, text, **kwargs):
        ts = self.send(text, **kwargs)
        before = len(self.calls)
        self.tick()
        if len(self.calls) == before:
            raise AssertionError("Expected an actual model input")
        self.deliver()
        return ts

    def wait_for_approval(self, channel="D1"):
        self.send("first", channel=channel)
        self.tick(TaskFailure("quota", "quota exhausted"))
        if self.state.status(1)["status"] != "awaiting_approval" or self.aliases != ["A"]:
            raise AssertionError("Unexpected execution before approval")
        self.deliver()
        prompts = [p for p in self.posts if "允许 #1" in p["text"]]
        if len(prompts) != 1:
            raise AssertionError("No approval prompt")
        row = self.state.db.execute("SELECT message_ts FROM approvals WHERE task_id=1").fetchone()
        return row["message_ts"]

    def command(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            cli(lambda config: self.harness, ["--home", str(self.home), *args])
        return out.getvalue()

    @property
    def aliases(self):
        return [call[0] for call in self.calls]

    @property
    def prompt(self):
        return self.calls[-1][1]

    @property
    def used(self):
        return self.rows("SELECT coalesce(sum(used),0) FROM policy_days")[0][0]

    def final(self, task, status="succeeded"):
        prefix = f"Task #{task} · {status}"
        return [p for p in self.posts if p["text"].startswith(prefix)]
