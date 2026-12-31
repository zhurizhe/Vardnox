"""Deterministic list/threshold/content/link/state capabilities."""
import tempfile
import unittest
from pathlib import Path

from vardnox.core import capabilities, dataops
from vardnox.core.capabilities import CapabilityError
from vardnox.core.state import State
from vardnox.home import initialize


def run(ctx, cap, **fields):
    step = {"id": "s", "cap": cap, **fields}
    return capabilities.execute_step(ctx, step)


class DataOpsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        initialize(self.home)
        self.ctx = capabilities.Context(home=self.home, run_id=1, allowed_roots=[self.root],
                                        goal_inputs={}, max_bytes=1000000)

    def test_list_merge_filter_sort_limit(self):
        a = [{"id": 1, "title": "a", "pull_request": {"url": "x"}},
             {"id": 2, "title": "b"}]
        b = [{"id": 2, "title": "b"}, {"id": 3, "title": "c", "date": "2027-01-01"}]
        merged = run(self.ctx, "list.merge@1", inputs=[a, b])
        self.assertEqual(merged["count"], 4)
        self.assertEqual(merged["input_counts"], [2, 2])
        self.ctx.step_outputs["merged"] = merged
        no_pr = run(self.ctx, "list.filter@1", items="step:merged", field="pull_request",
                    not_exists=True)
        self.assertEqual([i["id"] for i in no_pr["items"]], [2, 2, 3])
        self.assertEqual(no_pr["total"], 4)
        titled = run(self.ctx, "list.filter@1", items="step:merged", field="title",
                     **{"in": ["b", "c"]})
        self.assertEqual(titled["count"], 3)
        with_date = run(self.ctx, "list.filter@1", items="step:merged", field="date", exists=True)
        self.assertEqual(with_date["count"], 1)
        sorted_items = run(self.ctx, "list.sort@1", items="step:merged", field="id", order="desc")
        self.assertEqual([i["id"] for i in sorted_items["items"]], [3, 2, 2, 1])
        missing_last = run(self.ctx, "list.sort@1", items="step:merged", field="date", order="asc")
        self.assertEqual(missing_last["items"][0]["id"], 3)
        self.assertNotIn("date", missing_last["items"][-1])
        self.ctx.step_outputs["sorted"] = sorted_items
        first_two = run(self.ctx, "list.limit@1", items="step:sorted", count=2)
        self.assertEqual([i["id"] for i in first_two["items"]], [3, 2])
        last_two = run(self.ctx, "list.limit@1", items="step:sorted", count=2, **{"from": "last"})
        self.assertEqual([i["id"] for i in last_two["items"]], [2, 1])
        with self.assertRaises(CapabilityError) as caught:
            run(self.ctx, "list.filter@1", items="step:merged", field="title")
        self.assertEqual(caught.exception.code, "invalid_input")

    def test_number_threshold_and_unknown(self):
        items = [
            {"key": "high", "value": 150, "local": 140},
            {"key": "equal", "value": 100, "local": 100},
            {"key": "low", "value": 50, "local": 60},
            {"key": "missing", "value": None, "local": 10},
            {"key": "bad", "value": "n/a"},
        ]
        out = run(self.ctx, "number.threshold@1", items=items, value_field="value",
                  threshold=100, operator="le", baseline_field="local")
        by_key = {e["item_key"]: e for e in out["items"]}
        self.assertEqual(out["alerts"], 2)
        self.assertEqual(out["unknowns"], 2)
        self.assertFalse(by_key["high"]["alert"])
        self.assertTrue(by_key["equal"]["alert"])
        self.assertTrue(by_key["low"]["alert"])
        self.assertIsNone(by_key["missing"]["alert"])
        self.assertEqual(by_key["missing"]["reason"], "missing_value")
        self.assertIsNone(by_key["missing"]["diff"])
        self.assertEqual(by_key["bad"]["reason"], "not_numeric")
        self.assertEqual(by_key["high"]["diff"], 10)
        self.assertEqual(by_key["low"]["diff"], -10)
        per_item = run(self.ctx, "number.threshold@1",
                       items=[{"key": "x", "value": 5, "limit": 10},
                              {"key": "y", "value": 15, "limit": 10}],
                       threshold_field="limit", operator="gt")
        self.assertEqual([e["alert"] for e in per_item["items"]], [False, True])
        with self.assertRaises(CapabilityError):
            run(self.ctx, "number.threshold@1", items=items, threshold=1, operator="bad")

    def test_content_check(self):
        page = {"text": "欢迎访问 MARKER-OK 页面"}
        self.ctx.step_outputs["p"] = page
        ok = run(self.ctx, "content.check@1", text="step:p", must_contain=["MARKER-OK"],
                 must_not_contain=["维护中"])
        self.assertTrue(ok["passed"])
        bad = run(self.ctx, "content.check@1", text="step:p", must_contain=["MISSING"])
        self.assertFalse(bad["passed"])
        self.assertEqual(bad["missing"], ["MISSING"])
        forbidden = run(self.ctx, "content.check@1", text="step:p", must_not_contain=["访问"])
        self.assertFalse(forbidden["passed"])
        self.assertEqual(forbidden["forbidden_found"], ["访问"])

    def test_links_screen(self):
        links = [
            {"url": "http://127.0.0.1:9/ch/entry", "text": "入口"},
            {"url": "http://127.0.0.1:9/admin/delete?id=1", "text": "查看详情"},
            {"url": "https://other.example/page", "text": "外部"},
        ]
        out = run(self.ctx, "links.screen@1", links=links, base_url="http://127.0.0.1:9/")
        by_url = {i["url"]: i for i in out["items"]}
        self.assertFalse(by_url["http://127.0.0.1:9/ch/entry"]["write_like"])
        self.assertTrue(by_url["http://127.0.0.1:9/admin/delete?id=1"]["write_like"])
        self.assertIn("delete", by_url["http://127.0.0.1:9/admin/delete?id=1"]["matched"])
        self.assertTrue(by_url["https://other.example/page"]["external"])
        self.assertEqual(out["external_count"], 1)
        self.assertEqual(out["write_like_count"], 1)

    def test_dedupe_key_fields_marks_date_uncertain(self):
        items = [
            {"url": "http://a/1", "title": "需求A", "date": "2027-01-02", "source": "s1"},
            {"url": "http://b/repost", "title": "需求A", "date": "2027-01-03", "source": "s2"},
            {"url": "http://a/2", "title": "需求B", "source": "s1"},
        ]
        out = run(self.ctx, "data.dedupe@1", items=items, key_fields=["title"])
        self.assertEqual(out["count"], 2)
        a = [i for i in out["items"] if i["title"] == "需求A"][0]
        self.assertEqual(a["original_urls"], ["http://a/1", "http://b/repost"])
        self.assertEqual(a["sources"], ["s1", "s2"])
        self.assertTrue(a["date_uncertain"])
        self.assertEqual(a["dates"], ["2027-01-02", "2027-01-03"])
        b = [i for i in out["items"] if i["title"] == "需求B"][0]
        self.assertNotIn("date", b)

    def test_state_models_snapshot(self):
        state = State(self.home)
        self.addCleanup(state.db.close)
        config = {"models": {
            "candidates": [
                {"alias": "stub", "provider": "p", "model": "m1", "credential": "KEY_X",
                 "enabled": True, "permission": "auto", "pricing": "free",
                 "data_classes": ["personal", "public"]},
                {"alias": "never", "provider": "p", "model": "m2", "credential": "KEY_X",
                 "enabled": True, "permission": "auto", "pricing": "free",
                 "data_classes": ["personal"]},
                {"alias": "off", "provider": "p", "model": "m3", "credential": "KEY_X",
                 "enabled": False, "permission": "auto", "pricing": "unknown",
                 "data_classes": ["personal"]},
            ]},
            "providers": {"p": {"base_url": "https://example.test/v1", "wire_api": "responses"}}}
        with state.write_transaction():
            state.db.execute("INSERT INTO call_attempts(task_id,day,charged_at,attempt_no,alias,"
                             "model,outcome,error_code,finished_at) VALUES "
                             "(1,'2027-01-01',1.0,1,'stub','m1','success',NULL,2.0)")
            state.db.execute("INSERT INTO model_cooldowns(pool_key,until,reason,updated) "
                             "VALUES ('p:KEY_X',123.0,'rate_limit',1.0)")
        ctx = capabilities.Context(home=self.home, run_id=1, allowed_roots=[self.root],
                                   goal_inputs={}, max_bytes=1000, state=state, config=config)
        out = run(ctx, "state.models@1")
        by_alias = {c["alias"]: c for c in out["candidates"]}
        self.assertEqual(set(by_alias), {"stub", "never", "off"})
        self.assertFalse(by_alias["off"]["enabled"])
        self.assertEqual(by_alias["stub"]["pricing"], "free")
        self.assertIn("stub", out["last_attempts"])
        self.assertNotIn("never", out["last_attempts"])
        self.assertEqual(out["last_attempts"]["stub"]["outcome"], "success")
        self.assertEqual(out["cooldowns"][0]["pool_key"], "p:KEY_X")
        self.assertTrue(out["observed_at"].endswith("Z"))
        no_state = capabilities.Context(home=self.home, run_id=1, allowed_roots=[self.root],
                                        goal_inputs={}, max_bytes=1000)
        with self.assertRaises(CapabilityError) as caught:
            run(no_state, "state.models@1")
        self.assertEqual(caught.exception.code, "state_unavailable")


if __name__ == "__main__":
    unittest.main()
