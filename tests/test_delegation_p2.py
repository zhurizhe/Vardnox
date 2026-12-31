"""P2 acceptance: transport protocol completeness, data routing and quota accounting."""
import json
import os
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from test_delegation_p1 import P1Base, completed

from vardnox.core import delegation, quota, transport
from vardnox.core.errors import TaskFailure
from vardnox.core.models import load_models_config


def sse(events):
    chunks = []
    for event, payload in events:
        chunks.append(f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n")
    return "".join(chunks)


def responses_stream(response_id, parts, *, done_text=None, complete=True, seq_start=0,
                     completed_id=None, completed_text=None):
    events = []
    seq = seq_start
    events.append(("response.created", {"type": "response.created", "sequence_number": seq,
                                        "response": {"id": response_id, "status": "in_progress"}}))
    seq += 1
    for part in parts:
        events.append(("response.output_text.delta",
                       {"type": "response.output_text.delta", "sequence_number": seq,
                        "delta": part}))
        seq += 1
    text = "".join(parts) if done_text is None else done_text
    events.append(("response.output_text.done",
                   {"type": "response.output_text.done", "sequence_number": seq, "text": text}))
    seq += 1
    if complete:
        final_text = "".join(parts) if completed_text is None else completed_text
        events.append(("response.completed",
                       {"type": "response.completed", "sequence_number": seq,
                        "response": {"id": completed_id or response_id, "status": "completed",
                                     "output": [{"type": "message", "role": "assistant",
                                                 "content": [{"type": "output_text",
                                                              "text": final_text}]}],
                                     "usage": {"total_tokens": 4}}}))
    return sse(events)


def chat_stream(chunks, *, done=True, ident="chat_s"):
    lines = []
    for chunk in chunks:
        lines.append(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n")
    if done:
        lines.append("data: [DONE]\n\n")
    return "".join(lines)


def chat_chunk(content=None, *, finish=None, ident="chat_s", choices=True, usage=None,
               role=None, refusal=None, tool_calls=None, index=0):
    delta = {}
    if role:
        delta["role"] = role
    if content is not None:
        delta["content"] = content
    if refusal:
        delta["refusal"] = refusal
    if tool_calls:
        delta["tool_calls"] = tool_calls
    payload = {"id": ident, "choices": ([{"index": index, "delta": delta,
                                          "finish_reason": finish}] if choices else []),
               "usage": usage}
    return payload


class P2Base(P1Base):
    def setUp(self):
        super().setUp()

    def configure(self, candidates, *, wire="responses", quotas=None, daily=100,
                  delegation_extra="enabled = false"):
        lines = [
            "execution_enabled = true", "timeout_seconds = 60",
            "[slack]", "enabled = false",
            "[policy]", "failure_threshold = 3", f"daily_call_limit = {daily}",
            "[delegation]", delegation_extra,
        ]
        providers = set()
        for candidate in candidates:
            lines.append("[[models.candidates]]")
            for key, value in candidate.items():
                if key == "provider_config":
                    continue
                lines.append(f"{key} = {json.dumps(value)}")
            providers.add(candidate.get("provider", "p"))
        for provider in providers:
            lines.append(f"[providers.{provider}]")
            lines.append(f'base_url = "http://127.0.0.1:{self.server.port}/v1"')
            lines.append(f'wire_api = "{wire}"')
        quotas = quotas or {}
        for pool, spec in quotas.items():
            lines.append(f'[quotas."{pool}"]')
            for key, value in spec.items():
                lines.append(f"{key} = {json.dumps(value)}")
        self.raw_config = "\n".join(lines) + "\n"
        (self.home / "config.toml").write_text(self.raw_config, encoding="utf-8")
        return self.raw_config

    def catalog(self):
        from vardnox.core.governance import read_config
        return load_models_config(read_config(self.home))

    def reset_transport(self):
        with self.state.write_transaction():
            for table in ("transport_requests", "quota_pools", "quota_alerts", "approvals",
                          "policy_days", "policy_events"):
                self.state.db.execute(f"DELETE FROM {table}")
            self.state.db.execute("""UPDATE policy_state SET failure_count=0,pause_reason=NULL,
                pause_task_id=NULL,clock_paused=0,last_day=NULL WHERE id=1""")
        self.server.requests.clear()
        self.server.queue.clear()

    def tcall(self, alias, prompt="hi", **kwargs):
        from vardnox.core.governance import read_config
        candidate = self.catalog().by_alias(alias)
        return transport.call_model(self.state, read_config(self.home), candidate, prompt,
                                    timeout=10, now=self.clock.return_value, **kwargs)


class ProtocolTests(P2Base):
    def test_m01_complete_text_for_both_protocols_stream_and_non_stream(self):
        self.configure([{"alias": "A", "provider": "p", "model": "m", "credential": "KEY_A",
                         "permission": "auto", "pricing": "free"}])
        # Responses non-stream
        self.server.push(completed("中文答案", "resp_1"))
        result = self.tcall("A", "q1")
        self.assertEqual(result["text"], "中文答案")
        self.assertEqual(self.server.requests[-1]["path"], "/v1/responses")
        # Chat non-stream
        self.configure([{"alias": "A", "provider": "p", "model": "m", "credential": "KEY_A",
                         "permission": "auto", "pricing": "free"}], wire="chat")
        self.server.push(completed("聊天答案", "chat_1", wire="chat"))
        result = self.tcall("A", "q2")
        self.assertEqual(result["text"], "聊天答案")
        self.assertEqual(self.server.requests[-1]["path"], "/v1/chat/completions")
        # Responses stream: Chinese across byte chunks, heartbeat comments, usage.
        self.configure([{"alias": "A", "provider": "p", "model": "m", "credential": "KEY_A",
                         "permission": "auto", "pricing": "free"}])
        raw = responses_stream("resp_s", ["你", "好", "！"])
        raw = ": heartbeat\n\n" + raw
        self.server.push(("sse", raw))
        result = self.tcall("A", "q3", stream=True)
        self.assertEqual(result["text"], "你好！")
        # Chat stream with trailing usage-only chunk.
        self.configure([{"alias": "A", "provider": "p", "model": "m", "credential": "KEY_A",
                         "permission": "auto", "pricing": "free"}], wire="chat")
        raw = chat_stream([
            chat_chunk("你", role="assistant"),
            chat_chunk("好"),
            chat_chunk(None, finish="stop"),
            chat_chunk(choices=False, usage={"total_tokens": 3}),
        ])
        self.server.push(("sse", raw))
        result = self.tcall("A", "q4", stream=True)
        self.assertEqual(result["text"], "你好")

    def test_m02_responses_stream_negatives_never_succeed(self):
        self.configure([{"alias": "A", "provider": "p", "model": "m", "credential": "KEY_A",
                         "permission": "auto", "pricing": "free"}])
        cases = []
        # failed / incomplete statuses
        for status in ("failed", "incomplete"):
            payload = {"id": "r", "status": status,
                       "output": [{"type": "message", "role": "assistant",
                                   "content": [{"type": "output_text", "text": "x"}]}]}
            cases.append(("status_" + status, completed(status=status) if False else payload))
        # only delta, only done, missing completed
        cases.append(("only_delta", ("sse", sse([
            ("response.created", {"type": "response.created", "sequence_number": 0,
                                  "response": {"id": "r", "status": "in_progress"}}),
            ("response.output_text.delta", {"type": "response.output_text.delta",
                                            "sequence_number": 1, "delta": "x"})]))))
        cases.append(("only_done", ("sse", sse([
            ("response.output_text.done", {"type": "response.output_text.done",
                                           "sequence_number": 0, "text": "x"})]))))
        cases.append(("wrong_id", ("sse", responses_stream("r1", ["x"], completed_id="r2"))))
        cases.append(("text_mismatch", ("sse", responses_stream("r1", ["a", "b"],
                                                                 completed_text="abx"))))
        gap = responses_stream("r1", ["x"])
        gap = gap.replace('"sequence_number": 1', '"sequence_number": 5')
        cases.append(("sequence_gap", ("sse", gap)))
        completed_with_error = responses_stream("r1", ["x"]).replace(
            '"status": "completed"', '"status": "completed", "error": {"code": "bad"}')
        cases.append(("completed_error", ("sse", completed_with_error)))
        for name, spec in cases:
            with self.subTest(case=name):
                self.reset_transport()
                self.server.push(spec)
                with self.assertRaises(transport.TransportError) as caught:
                    self.tcall("A", "q", stream=isinstance(spec, tuple) and spec[0] == "sse")
                self.assertNotEqual(caught.exception.code, "ok")
                self.assertEqual(len(self.server.requests), 1)
                # Billing unknown on protocol failure: reservation is kept, no retry.
                row = self.state.db.execute(
                    "SELECT phase, reserved_amount FROM transport_requests").fetchone()
                self.assertEqual(row["phase"], "unknown")
                # No automatic second request.
                self.assertEqual(len(self.server.requests), 1)

    def test_m03_chat_negatives_never_succeed(self):
        self.configure([{"alias": "A", "provider": "p", "model": "m", "credential": "KEY_A",
                         "permission": "auto", "pricing": "free"}], wire="chat")
        cases = [
            ("no_stop", completed("x", wire="chat") | {"choices": [
                {"index": 0, "finish_reason": "length",
                 "message": {"role": "assistant", "content": "x"}}]}),
            ("content_filter", {"id": "c", "choices": [{"index": 0, "finish_reason": "content_filter",
                                                         "message": {"role": "assistant",
                                                                     "content": "x"}}]}),
            ("refusal", {"id": "c", "choices": [{"index": 0, "finish_reason": "stop",
                                                  "message": {"role": "assistant", "content": "x",
                                                              "refusal": "no"}}]}),
            ("dangling_tool", {"id": "c", "choices": [{"index": 0, "finish_reason": "tool_calls",
                                                        "message": {"role": "assistant",
                                                                    "content": "x",
                                                                    "tool_calls": [{"id": "1"}]}}]}),
            ("multi_choice", {"id": "c", "choices": [
                {"index": 0, "finish_reason": "stop",
                 "message": {"role": "assistant", "content": "a"}},
                {"index": 1, "finish_reason": "stop",
                 "message": {"role": "assistant", "content": "b"}}]}),
            ("missing_done", ("sse", chat_stream([chat_chunk("x"), chat_chunk(None, finish="stop")],
                                                 done=False))),
            ("only_done", ("sse", chat_stream([chat_chunk(None, finish="stop")]))),
            ("no_stop_stream", ("sse", chat_stream([chat_chunk("x")]))),
            ("length_stream", ("sse", chat_stream([chat_chunk("x", finish="length")]))),
            ("id_change", ("sse", chat_stream([chat_chunk("x", ident="c1"),
                                               chat_chunk("y", ident="c2"),
                                               chat_chunk(None, finish="stop", ident="c2")]))),
            ("tool_stream", ("sse", chat_stream([chat_chunk("x", tool_calls=[{"id": "1"}]),
                                                 chat_chunk(None, finish="stop")]))),
        ]
        for name, spec in cases:
            with self.subTest(case=name):
                self.reset_transport()
                self.server.push(spec)
                with self.assertRaises(transport.TransportError):
                    self.tcall("A", "q", stream=isinstance(spec, tuple))
                self.assertEqual(len(self.server.requests), 1)
                self.assertIsNone(self.state.db.execute(
                    "SELECT 1 FROM transport_requests WHERE status='success'").fetchone())

    def test_m04_empty_bad_json_wrong_type_and_size_limits(self):
        self.configure([{"alias": "A", "provider": "p", "model": "m", "credential": "KEY_A",
                         "permission": "auto", "pricing": "free"}])
        cases = [
            ("empty", completed("")),
            ("whitespace", completed("   ")),
            ("json_string", "not-an-object"),
            ("error_body", {"error": {"code": "bad"}, "id": "r"}),
            ("html", "plain"),
        ]
        for name, spec in cases:
            with self.subTest(case=name):
                self.reset_transport()
                self.server.push(spec)
                with self.assertRaises(transport.TransportError):
                    self.tcall("A", "q")
                self.assertIsNone(self.state.db.execute(
                    "SELECT 1 FROM transport_requests WHERE status='success'").fetchone())
        # Size limit enforced before parsing.
        self.reset_transport()
        self.server.push(completed("x" * 200))
        with self.assertRaises(transport.TransportError) as caught:
            self.tcall("A", "q", max_bytes=50)
        self.assertEqual(caught.exception.code, "response_too_large")
        self.assertEqual(self.state.db.execute(
            "SELECT phase FROM transport_requests").fetchone()[0], "unknown")

    def test_m05_tools_unsupported_and_rejected_before_any_request(self):
        self.configure([{"alias": "A", "provider": "p", "model": "m", "credential": "KEY_A",
                         "permission": "auto", "pricing": "free"}])
        with self.assertRaises(transport.TransportError) as caught:
            self.tcall("A", "q", tools=["browser"])
        self.assertEqual(caught.exception.code, "unsupported_tools")
        self.assertEqual(self.server.requests, [])
        # Data class mismatch is rejected before request as well.
        self.configure([{"alias": "A", "provider": "p", "model": "m", "credential": "KEY_A",
                         "permission": "auto", "pricing": "free",
                         "data_classes": ["personal"]}])
        with self.assertRaises(transport.TransportError) as caught:
            self.tcall("A", "q", data_class="public")
        self.assertEqual(caught.exception.code, "data_class_not_allowed")
        self.assertEqual(self.server.requests, [])
        # Unknown cost is never treated as free.
        self.configure([{"alias": "A", "provider": "p", "model": "m", "credential": "KEY_A",
                         "permission": "auto"}])
        with self.assertRaises(transport.TransportError) as caught:
            self.tcall("A", "q")
        self.assertEqual(caught.exception.code, "unknown_cost")
        self.assertEqual(self.server.requests, [])


class RoutingAndQuotaTests(P2Base):
    def test_m06_public_private_routing_and_private_text_isolation(self):
        self.configure([
            {"alias": "P", "provider": "p", "model": "mP", "credential": "KEY_A",
             "permission": "auto", "pricing": "free", "data_classes": ["personal"]},
            {"alias": "U", "provider": "p", "model": "mU", "credential": "KEY_A",
             "permission": "auto", "pricing": "free", "data_classes": ["public"]},
        ], delegation_extra=(f'enabled = true\nallowed_roots = [{json.dumps(str(self.root))}]\n'
                             'max_model_calls = 2'))
        # Private rule/memory content is never sent to the planner.
        (self.home / "memory/MEMORY.md").write_text("PRIVATE_MEMORY_MARKER")
        (self.home / "constitution/CONSTITUTION.md").write_text("PRIVATE_RULE_MARKER")
        (self.home / "identity/USER.md").write_text("PRIVATE_USER_MARKER")
        data = self.write_input("data.txt", "PRIVATE_FILE_MARKER 2026-01-05 01:00-02:00 UTC 甲\n")
        plan = {"revision": 1, "steps": [
            {"id": "a", "cap": "file.read@1", "input": "ref:data"},
            {"id": "b", "cap": "report.render@1", "title": "公开报告"}], "checks": []}
        self.server.plan(plan)
        result = self.delegate("生成公开摘要", "--data-class", "public",
                               "--input", f"data={data}")
        self.tick()
        body = json.dumps(self.server.requests[-1]["body"], ensure_ascii=False)
        self.assertIn("生成公开摘要", body)
        self.assertIn("data", body)
        for secret in ("PRIVATE_MEMORY_MARKER", "PRIVATE_RULE_MARKER", "PRIVATE_USER_MARKER",
                       "PRIVATE_FILE_MARKER", str(self.root)):
            self.assertNotIn(secret, body)
        # Public task used the public candidate; personal uses the personal one.
        models = [r["body"]["model"] for r in self.server.requests]
        self.assertEqual(models, ["mU"])
        self.reset_transport()
        self.server.plan(plan)
        result2 = self.delegate("生成私密摘要", "--input", f"data={data}")
        self.tick()
        self.assertEqual(self.server.requests[-1]["body"]["model"], "mP")
        # After switching config order, public still cannot go to personal-only.
        self.reset_transport()
        self.configure([
            {"alias": "P", "provider": "p", "model": "mP", "credential": "KEY_A",
             "permission": "auto", "pricing": "free", "data_classes": ["personal"]},
        ], delegation_extra=(f'enabled = true\nallowed_roots = [{json.dumps(str(self.root))}]\n'
                             'max_model_calls = 2'))
        result3 = self.delegate("公开任务", "--data-class", "public")
        self.tick()
        self.assertEqual(self.task_status(result3["task_id"])["status"], "failed")
        self.assertEqual(self.server.requests, [])

    def test_m07_pools_shared_independent_limits_and_concurrency(self):
        self.configure([
            {"alias": "A", "provider": "p", "model": "mA", "credential": "KEY_A",
             "permission": "auto", "pricing": "free", "limit_pool": "shared"},
            {"alias": "A2", "provider": "p", "model": "mA2", "credential": "KEY_A",
             "permission": "auto", "pricing": "free", "limit_pool": "shared"},
            {"alias": "B", "provider": "p", "model": "mB", "credential": "KEY_B",
             "permission": "auto", "pricing": "free", "limit_pool": "other"},
        ], quotas={"shared": {"max_requests": 2}, "other": {"max_requests": 10}},
            daily=100)
        os.environ["KEY_B"] = "synthetic-b"
        for _ in range(2):
            self.server.push(completed("ok"))
            self.tcall("A")
        self.server.queue.clear()
        with self.assertRaises(transport.TransportError) as caught:
            self.tcall("A")
        self.assertEqual(caught.exception.code, "pool_exhausted")
        with self.assertRaises(transport.TransportError) as caught:
            self.tcall("A2")
        self.assertEqual(caught.exception.code, "pool_exhausted")
        self.assertEqual(len(self.server.requests), 2)
        self.server.push(completed("b-ok"))
        self.assertEqual(self.tcall("B")["text"], "b-ok")
        self.assertEqual(len(self.server.requests), 3)
        # Concurrent reservation at the last remaining slot: exactly one wins.
        self.reset_transport()
        self.server.push(completed("ok"))
        self.tcall("A")  # one of two used
        self.server.requests.clear()
        barrier = threading.Barrier(2)
        results = []
        from vardnox.core.governance import read_config
        config = read_config(self.home)

        def worker(alias):
            from vardnox.core.state import State
            state = State(self.home)
            try:
                candidate = load_models_config(config).by_alias(alias)
                barrier.wait(timeout=5)
                rid = quota.reserve(state, candidate, config, now=self.clock.return_value)
                results.append(("ok", rid))
            except Exception as exc:
                results.append(("err", getattr(exc, "code", type(exc).__name__)))
            finally:
                state.db.close()

        threads = [threading.Thread(target=worker, args=(alias,)) for alias in ("A", "A2")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(sorted(r[0] for r in results), ["err", "ok"])
        self.assertEqual(len(self.server.requests), 0)

    def test_m07_global_daily_limit_stops_model_calls(self):
        self.configure([{"alias": "A", "provider": "p", "model": "m", "credential": "KEY_A",
                         "permission": "auto", "pricing": "free"}], daily=1)
        self.server.push(completed("ok"))
        self.tcall("A")
        with self.assertRaises(transport.TransportError) as caught:
            self.tcall("A")
        self.assertEqual(caught.exception.code, "daily_budget")
        self.assertEqual(len(self.server.requests), 1)

    def test_m08_balance_freshness_stale_and_late_samples(self):
        self.configure([{"alias": "A", "provider": "p", "model": "m", "credential": "KEY_A",
                         "permission": "auto", "pricing": "free"}])
        now = self.clock.return_value
        quota.record_balance(self.state, "p:KEY_A", 500, "USD", "api", sampled_at=now,
                             expires_at=now + 60, now=now)
        snap = quota.pool_snapshot(self.state.db, "p:KEY_A", now + 10)
        self.assertTrue(snap["balance_known"])
        self.assertEqual(snap["balance"], 500)
        snap2 = quota.pool_snapshot(self.state.db, "p:KEY_A", now + 61)
        self.assertFalse(snap2["balance_known"])
        self.assertIsNone(snap2["balance"])
        # A late older sample must not overwrite a newer observation.
        quota.record_balance(self.state, "p:KEY_A", 900, "USD", "api", sampled_at=now + 20,
                             expires_at=now + 120, now=now + 20)
        quota.record_balance(self.state, "p:KEY_A", 100, "USD", "api", sampled_at=now + 5,
                             expires_at=now + 120, now=now + 30)
        snap3 = quota.pool_snapshot(self.state.db, "p:KEY_A", now + 25)
        self.assertEqual(snap3["balance"], 900)
        # Free route still runs with unknown balance under local limits; paid route
        # does not auto-run because approval is required.
        self.server.push(completed("ok"))
        self.assertEqual(self.tcall("A")["text"], "ok")
        self.configure([{"alias": "P", "provider": "p", "model": "m", "credential": "KEY_A",
                         "permission": "paid", "pricing": "paid", "unit_price": 10}])
        with self.assertRaises(transport.TransportError) as caught:
            self.tcall("P")
        self.assertIn(caught.exception.code, ("approval_required", "pool_exhausted"))

    def test_m09_m11_switch_only_on_trusted_429_or_quota(self):
        self.configure([
            {"alias": "A", "provider": "p", "model": "mA", "credential": "KEY_A",
             "permission": "auto", "pricing": "free", "limit_pool": "pa"},
            {"alias": "B", "provider": "p", "model": "mB", "credential": "KEY_A",
             "permission": "auto", "pricing": "free", "limit_pool": "pb"},
            {"alias": "C", "provider": "p", "model": "mC", "credential": "KEY_A",
             "permission": "auto", "pricing": "free", "limit_pool": "pc"},
        ], delegation_extra=(f'enabled = true\nallowed_roots = [{json.dumps(str(self.root))}]\n'
                             'max_model_calls = 3'))
        from vardnox.core.governance import read_config
        config = read_config(self.home)
        plan = {"revision": 1, "steps": [
            {"id": "a", "cap": "report.render@1", "title": "ok"}], "checks": []}
        self.server.push(("status", 429, {"Content-Type": "application/json", "Retry-After": "30"},
                          {"error": "rate_limit_exceeded"}))
        self.server.push(("status", 429, {"Content-Type": "application/json", "Retry-After": "30"},
                          {"error": "rate_limit_exceeded"}))
        self.server.plan(plan)
        result = delegation.submit_goal(
            self.state, config, self.home, owner="U1", binding="A1:T1:U1:B1", channel=None,
            thread_ts=None, request_text="goal", goal_text="goal", intent="execute", now=self.clock.return_value)
        self.tick()
        self.assertEqual(self.task_status(result["task_id"])["status"], "succeeded")
        self.assertEqual([r["body"]["model"] for r in self.server.requests],
                         ["mA", "mB", "mC"])
        receipts = [json.loads(r[0]) for r in self.state.db.execute(
            "SELECT provider_receipt FROM transport_requests ORDER BY id")]
        self.assertEqual([r["http_status"] for r in receipts], [429, 429, 200])
        self.assertTrue(all(r["billing_evidence"] == "unverified" for r in receipts))
        self.assertTrue(all(r["origin"] == "gateway_or_loopback" for r in receipts))
        pools = {r["pool_key"]: dict(r) for r in self.state.db.execute(
            "SELECT * FROM quota_pools").fetchall()}
        self.assertEqual(pools["pa"]["used_requests"], 1)
        self.assertEqual(pools["pa"]["reserved_requests"], 0)
        self.assertEqual(pools["pa"]["cooldown_until"], self.clock.return_value + 30)
        self.assertEqual(pools["pa"]["cooldown_reason"], "rate_limit")
        self.assertEqual(pools["pb"]["used_requests"], 1)
        self.assertEqual(pools["pc"]["used_requests"], 1)
        self.assertEqual(pools["pc"]["reserved_requests"], 0)
        # 401/5xx/body-text errors do not switch candidates.
        for index, spec in enumerate([
            ("status", 401, {"Content-Type": "application/json"}, {"error": "unauthorized"}),
            ("status", 500, {"Content-Type": "application/json"}, {"error": "server_error"}),
            completed("429 rate limit mentioned in body"),
        ]):
            with self.subTest(case=index):
                self.reset_transport()
                self.server.push(spec)
                if index == 2:
                    self.server.push(completed("should-not-be-used"))
                with self.assertRaises(delegation.DelegationError):
                    delegation.call_planner(
                        self.state, config, self.home, run_id=1, goal_text="g", inputs={},
                        delegation_config=delegation.DelegationConfig(enabled=True),
                        data_class="personal", revision=1, now=self.clock.return_value)
                self.assertEqual(len(self.server.requests), 1)

    def test_m10_cooldown_retry_after_and_manual_quota_recovery(self):
        self.configure([{"alias": "A", "provider": "p", "model": "m", "credential": "KEY_A",
                         "permission": "auto", "pricing": "free"}])
        self.server.push(("status", 429, {"Content-Type": "application/json", "Retry-After": "12"},
                          {"error": "rate_limit_exceeded"}))
        with self.assertRaises(transport.TransportError) as caught:
            self.tcall("A")
        self.assertEqual((caught.exception.code, caught.exception.retry_after), ("rate_limit", 12))
        now = self.clock.return_value
        self.server.queue.clear()
        self.clock.return_value = now + 11
        with self.assertRaises(transport.TransportError) as caught:
            self.tcall("A")
        self.assertEqual(caught.exception.code, "cooling_down")
        self.assertEqual(len(self.server.requests), 1)
        self.clock.return_value = now + 12
        self.server.push(completed("ok"))
        self.assertEqual(self.tcall("A")["text"], "ok")
        self.assertEqual(len(self.server.requests), 2)
        # Invalid Retry-After defaults to 60 seconds; quota exhaustion without reset
        # needs manual recovery.
        self.reset_transport()
        self.server.push(("status", 429, {"Content-Type": "application/json", "Retry-After": "bad"},
                          {"error": "rate_limit_exceeded"}))
        with self.assertRaises(transport.TransportError) as caught:
            self.tcall("A")
        self.assertEqual(caught.exception.retry_after, 60)
        self.reset_transport()
        self.server.push(("status", 402, {"Content-Type": "application/json"},
                          {"error": "insufficient_quota"}))
        with self.assertRaises(transport.TransportError) as caught:
            self.tcall("A")
        self.assertEqual(caught.exception.code, "quota")
        self.assertIsNone(self.state.db.execute(
            "SELECT cooldown_until FROM quota_pools WHERE pool_key='p:KEY_A'").fetchone()[0])
        self.server.queue.clear()
        with self.assertRaises(transport.TransportError) as caught:
            self.tcall("A")
        self.assertEqual(caught.exception.code, "cooling_manual")
        quota.clear_cooldown(self.state, "p:KEY_A")
        self.server.push(completed("ok"))
        self.assertEqual(self.tcall("A")["text"], "ok")

    def test_m12_m13_paid_approval_binding_amounts_and_idempotent_settlement(self):
        self.configure([{"alias": "P", "provider": "p", "model": "m", "credential": "KEY_A",
                         "permission": "paid", "pricing": "paid", "unit_price": 100,
                         "currency": "USD"}], quotas={"p:KEY_A": {"max_requests": 10,
                                                                  "max_amount": 100}},
                       daily=100)
        from vardnox.core.governance import read_config
        config = read_config(self.home)
        candidate = self.catalog().by_alias("P")
        # Create a task bound to the run for approval recording.
        task_id = self.state.enqueue("paid task", self.clock.return_value)
        self.state.claim(self.clock.return_value)
        approval_id = self.state.pause_for_approval(
            task_id, candidate=candidate, reason="paid_route", context_scope="scope",
            now=self.clock.return_value, run_id=7, step_id="a", plan_revision=1,
            input_digest="d1", amount_cap=100, currency="USD")
        # pause_for_approval moved the task to awaiting_approval; approval is pending.
        self.assertTrue(self.state.decide_approval(approval_id, "approved", self.clock.return_value))
        # Wrong step/run/digest/cap/currency/candidate -> zero paid requests.
        bad_cases = [{"run_id": 8}, {"step_id": "b"}, {"plan_revision": 2},
                     {"input_digest": "d2"}]
        for changes in bad_cases:
            with self.subTest(changes=changes):
                with self.assertRaises(transport.TransportError) as caught:
                    self.tcall("P", approval_id=approval_id, amount=100,
                              run_id=changes.get("run_id", 7),
                              step_id=changes.get("step_id", "a"),
                              plan_revision=changes.get("plan_revision", 1),
                              input_digest=changes.get("input_digest", "d1"))
                self.assertEqual(caught.exception.code, "approval_mismatch")
                self.assertEqual(self.server.requests, [])
        # Valid approval: exactly one request; actual usage 60 releases 40.
        self.server.push(completed("PAID", "r1") | {"usage": {"total_tokens": 1, "cost": 60}})
        result = self.tcall("P", approval_id=approval_id, amount=100, run_id=7, step_id="a",
                           plan_revision=1, input_digest="d1")
        self.assertEqual(result["text"], "PAID")
        self.assertEqual(len(self.server.requests), 1)
        request_row = self.state.db.execute("SELECT * FROM transport_requests").fetchone()
        self.assertEqual((request_row["phase"], request_row["settled_amount"]),
                         ("settled", 60))
        pool = self.state.db.execute(
            "SELECT * FROM quota_pools WHERE pool_key='p:KEY_A'").fetchone()
        self.assertEqual((pool["used_amount"], pool["reserved_amount"], pool["used_requests"]),
                         (60, 0, 1))
        # Approval replay cannot authorize a second call.
        with self.assertRaises(transport.TransportError) as caught:
            self.tcall("P", approval_id=approval_id, amount=100, run_id=7, step_id="a",
                      plan_revision=1, input_digest="d1")
        self.assertEqual(caught.exception.code, "approval_required")
        self.assertEqual(len(self.server.requests), 1)
        # Duplicate identical settlement is idempotent; conflicting bill freezes and alerts.
        request_id = request_row["request_id"]
        quota.settle_success(self.state, request_id, usage_amount=60, now=self.clock.return_value)
        pool = self.state.db.execute(
            "SELECT * FROM quota_pools WHERE pool_key='p:KEY_A'").fetchone()
        self.assertEqual((pool["used_amount"], pool["reserved_amount"]), (60, 0))
        quota.reconcile(self.state, request_id, billed_amount=70, now=self.clock.return_value)
        self.assertEqual(self.state.db.execute(
            "SELECT count(*) FROM quota_alerts").fetchone()[0], 1)
        self.assertEqual(self.state.db.execute(
            "SELECT settled_amount FROM transport_requests WHERE request_id=?",
            (request_id,)).fetchone()[0], 60)
        # Over-cap approval and currency mismatch: zero requests.
        self.reset_transport()
        self.state.db.execute("UPDATE tasks SET status='running',started=? WHERE id=?",
                              (self.clock.return_value, task_id))
        self.state.db.execute("UPDATE tasks SET status='awaiting_approval' WHERE id=?", (task_id,))
        approval2 = self.state.pause_for_approval(
            task_id, candidate=candidate, reason="paid_route", context_scope="scope",
            now=self.clock.return_value, run_id=7, step_id="a", plan_revision=1,
            input_digest="d1", amount_cap=99, currency="USD")
        self.state.db.execute("UPDATE tasks SET status='awaiting_approval' WHERE id=?", (task_id,))
        self.state.decide_approval(approval2, "approved", self.clock.return_value)
        with self.assertRaises(transport.TransportError) as caught:
            self.tcall("P", approval_id=approval2, amount=100, run_id=7, step_id="a",
                      plan_revision=1, input_digest="d1")
        self.assertEqual(caught.exception.code, "approval_amount")
        self.assertEqual(self.server.requests, [])

    def test_m14_no_redirect_or_transparent_retry(self):
        self.configure([{"alias": "A", "provider": "p", "model": "m", "credential": "KEY_A",
                         "permission": "auto", "pricing": "free"}])
        self.server.push(("status", 302, {"Location": "/elsewhere", "Content-Type": "text/plain"},
                          {"redirect": True}))
        with self.assertRaises(transport.TransportError) as caught:
            self.tcall("A")
        self.assertEqual(caught.exception.code, "http_error")
        self.assertEqual(len(self.server.requests), 1)

    def test_m15_crash_unknown_reservation_reconcile_idempotent(self):
        self.configure([{"alias": "P", "provider": "p", "model": "m", "credential": "KEY_A",
                         "permission": "paid", "pricing": "paid", "unit_price": 100}],
                       quotas={"p:KEY_A": {"max_requests": 5, "max_amount": 500}})
        from vardnox.core.governance import read_config
        config = read_config(self.home)
        candidate = self.catalog().by_alias("P")
        task_id = self.state.enqueue("paid", self.clock.return_value)
        self.state.claim(self.clock.return_value)
        approval_id = self.state.pause_for_approval(
            task_id, candidate=candidate, reason="paid_route", context_scope="scope",
            now=self.clock.return_value, run_id=1, step_id="a", plan_revision=1,
            input_digest="d", amount_cap=100, currency="USD")
        self.state.db.execute("UPDATE tasks SET status='awaiting_approval' WHERE id=?", (task_id,))
        self.state.decide_approval(approval_id, "approved", self.clock.return_value)
        request_id = quota.reserve(self.state, candidate, config, now=self.clock.return_value,
                                   run_id=1, task_id=task_id, step_id="a", plan_revision=1,
                                   input_digest="d", approval_id=approval_id, amount=100)
        quota.mark_sending(self.state, request_id, self.clock.return_value)
        # Crash before settlement: restart keeps reservation and marks unknown.
        quota.recover_inflight(self.state, self.clock.return_value)
        row = self.state.db.execute("SELECT * FROM transport_requests WHERE request_id=?",
                                    (request_id,)).fetchone()
        self.assertEqual((row["phase"], row["reserved_amount"]), ("unknown", 100))
        pool = self.state.db.execute(
            "SELECT * FROM quota_pools WHERE pool_key='p:KEY_A'").fetchone()
        self.assertEqual((pool["reserved_amount"], pool["used_amount"]), (100, 0))
        # No automatic re-call; reconciliation settles once by request id.
        quota.reconcile(self.state, request_id, billed_amount=60, now=self.clock.return_value)
        quota.reconcile(self.state, request_id, billed_amount=60, now=self.clock.return_value)
        pool = self.state.db.execute(
            "SELECT * FROM quota_pools WHERE pool_key='p:KEY_A'").fetchone()
        self.assertEqual((pool["reserved_amount"], pool["used_amount"], pool["used_requests"]),
                         (0, 60, 1))
        self.assertEqual(self.server.requests, [])

    def test_m16_controlled_receipts_distinguish_local_rejection_and_billing(self):
        self.configure([{"alias":"A","provider":"p","model":"m","credential":"KEY_A",
                         "permission":"auto","pricing":"free"}])
        self.server.push(("status",429,{"Content-Type":"application/json","Retry-After":"30",
                                       "X-Request-ID":"synthetic-secret-not-logged"},
                          {"error":"rate_limit_exceeded"}))
        with self.assertRaises(transport.TransportError) as caught:
            self.tcall("A")
        self.assertEqual(caught.exception.http_status,429)
        row=self.state.db.execute("SELECT provider_receipt FROM transport_requests").fetchone()
        receipt=json.loads(row[0])
        self.assertEqual(receipt["http_status"],429)
        self.assertEqual(len(receipt["request_id_sha256"]),64)
        self.assertNotIn("synthetic-secret-not-logged",row[0])
        self.assertEqual(receipt["billing_evidence"],"unverified")
        with self.assertRaises(transport.TransportError) as caught:
            self.tcall("A")
        self.assertEqual(caught.exception.code,"cooling_down")
        self.assertIsNone(caught.exception.request_id)
        self.assertEqual(len(self.server.requests),1)
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM transport_requests").fetchone()[0],1)
        self.clock.return_value += 30
        self.server.push(completed("ok") | {"usage":{"total_tokens":7,"cost":0.25,
                                                      "secret":"must-not-be-stored"}})
        self.assertEqual(self.tcall("A")["text"],"ok")
        row=self.state.db.execute("SELECT provider_receipt,settled_amount FROM transport_requests ORDER BY id DESC").fetchone()
        receipt=json.loads(row[0])
        self.assertEqual(receipt["reported_tokens"],{"total_tokens":7})
        self.assertEqual(receipt["reported_cost_unverified_units"],0.25)
        self.assertEqual(receipt["billing_evidence"],"unverified")
        self.assertEqual(row[1],0)  # local free-route accounting is not provider settlement
        self.assertNotIn("must-not-be-stored",row[0])


if __name__ == "__main__":
    unittest.main()
