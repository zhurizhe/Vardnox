"""Regression tests for real HTTP inputs, periodic baseline integrity and publishing limits."""
import json
import ssl
from unittest.mock import patch
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from test_delegation_p1 import P1Base
from test_delegation_p3 import P3Base
from vardnox.core import delegation, capabilities


class PeriodicIntegrityTests(P1Base):
    def setUp(self):
        super().setUp()
        owner = self
        self.payloads = {}
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                status, items = owner.payloads[self.path]
                body = json.dumps(items).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"
        config = self.config_text().replace("max_revisions = 3", "max_revisions = 0")
        config = config.replace("[[models.candidates]]",
            f"allow_network = true\nweb_endpoints = {json.dumps([self.base])}\n[[models.candidates]]")
        (self.home / "config.toml").write_text(config)

    def periodic(self, steps):
        plan = {"revision": 1, "steps": steps, "checks": []}
        path = self.write_input("plan.json", json.dumps(plan))
        initial = self.delegate("周期测试", "--plan-file", path)
        self.tick()
        saved = json.loads(self.call("plan", "save", str(initial["run_id"])))["saved_plan_id"]
        start = self.clock.return_value + 600
        rule = delegation.create_rule_from_saved_plan(self.state, "U1", "A1:T1:U1:B1",
            saved, {"kind": "every", "spec": "60", "timezone": "UTC", "next_after": None}, now=start)
        self.state.db.execute("UPDATE delegation_rules SET next_due=? WHERE id=?", (start, rule["id"]))
        return rule["id"], start

    def run_window(self, rule, when):
        self.clock.return_value = when
        self.tick()
        row = self.state.db.execute("SELECT result FROM runs WHERE rule_id=? AND window_start=?",
                                    (rule, when)).fetchone()
        return json.loads(row["result"])

    def baseline(self, rule):
        row = self.state.db.execute("SELECT snapshot, window_end FROM run_baselines WHERE key=?",
                                    (f"rule:{rule}",)).fetchone()
        return tuple(row) if row else None

    def test_error_page_never_advances_complete_baseline(self):
        self.payloads = {"/a": (200, [{"id": 1}]), "/b": (200, [{"id": 2}])}
        rule, t = self.periodic([
            {"id": "a", "cap": "web.fetch@1", "url": self.base + "/a"},
            {"id": "pa", "cap": "json.parse@1", "text": "step:a"},
            {"id": "b", "cap": "web.fetch@1", "url": self.base + "/b"},
            {"id": "pb", "cap": "json.parse@1", "text": "step:b"},
            {"id": "merge", "cap": "list.merge@1", "inputs": ["step:pa", "step:pb"]},
        ])
        self.assertEqual(self.run_window(rule, t)["coverage"], "complete")
        old = self.baseline(rule)
        self.payloads["/b"] = (503, [])
        failed = self.run_window(rule, t + 60)
        self.assertNotEqual(failed["coverage"], "complete", failed)
        self.assertEqual(self.baseline(rule), old)
        self.assertEqual(failed["health"]["transition"], "anomaly")
        self.payloads["/b"] = (200, [{"id": 2}, {"id": 3}])
        recovered = self.run_window(rule, t + 120)
        self.assertEqual(recovered["diff"]["added"], [{"id": 3}])
        self.assertEqual(recovered["diff"]["removed"], [])
        self.assertEqual(recovered["health"]["transition"], "recovery")

    def test_json_parse_rejects_incomplete_http_observations(self):
        ctx = capabilities.Context(home=self.home, run_id=1, allowed_roots=[self.root],
                                   goal_inputs={}, max_bytes=10000)
        for status, truncated, code in [(206, False, "http_status"),
                (304, False, "http_status"), (429, False, "http_status"),
                (503, False, "http_status"), (200, True, "incomplete_data")]:
            with self.subTest(status=status, truncated=truncated):
                ctx.step_outputs["f"] = {"url": self.base, "status": status,
                    "content_type": "application/json", "sha256": "fixture",
                    "text": "[]", "truncated": truncated}
                with self.assertRaises(capabilities.CapabilityError) as caught:
                    capabilities.execute_step(ctx, {"id": "p", "cap": "json.parse@1", "text": "step:f"})
                self.assertEqual(caught.exception.code, code)
        ctx.step_outputs["f"].update(status=200, truncated=False)
        parsed = capabilities.execute_step(ctx, {"id": "p", "cap": "json.parse@1", "text": "step:f"})
        self.assertEqual(parsed["items"], [])

    def test_threshold_data_retains_baseline_on_http_error(self):
        self.payloads = {"/quota": (200, [{"id": "low", "remaining": 50}])}
        rule, t = self.periodic([
            {"id": "a", "cap": "web.fetch@1", "url": self.base + "/quota"},
            {"id": "b", "cap": "json.parse@1", "text": "step:a"},
            {"id": "c", "cap": "number.threshold@1", "items": "step:b",
             "value_field": "remaining", "threshold": 100, "operator": "le"},
        ])
        first = self.run_window(rule, t)
        self.assertEqual(first["coverage"], "complete")
        old = self.baseline(rule)
        self.payloads["/quota"] = (503, [])
        self.assertNotEqual(self.run_window(rule, t + 60)["coverage"], "complete")
        self.assertEqual(self.baseline(rule), old)
        self.payloads["/quota"] = (200, [])
        result = self.run_window(rule, t + 120)
        self.assertEqual(result["coverage"], "complete")
        self.assertEqual(len(result["diff"]["removed"]), 1)

    def test_rule_collection_timestamps_do_not_change_content(self):
        self.payloads = {"/rules": (200, [{"id": "r", "text": "Rule", "fetched_at": "first",
                                          "updated_at": "effective-v1"}])}
        rule, t = self.periodic([
            {"id": "a", "cap": "web.fetch@1", "url": self.base + "/rules"},
            {"id": "b", "cap": "json.parse@1", "text": "step:a"},
        ])
        self.run_window(rule, t)
        self.payloads["/rules"][1][0]["fetched_at"] = "second"
        self.assertFalse(self.run_window(rule, t + 60)["diff"]["changed_any"])
        self.payloads["/rules"][1][0]["updated_at"] = "effective-v2"
        self.assertTrue(self.run_window(rule, t + 120)["diff"]["changed_any"])

    def test_probe_preserves_status_transition(self):
        self.payloads = {"/health": (200, [])}
        rule, t = self.periodic([{"id": "a", "cap": "web.fetch@1",
                                   "url": self.base + "/health"}])
        self.run_window(rule, t)
        self.payloads["/health"] = (503, [])
        bad = self.run_window(rule, t + 60)
        self.assertEqual(bad["final"]["status"], 503)
        self.assertTrue(bad["diff"]["changed_any"])
        self.assertEqual(bad["health"]["transition"], "anomaly")
        repeated = self.run_window(rule, t + 120)
        self.assertFalse(repeated["diff"]["changed_any"])
        self.assertEqual(repeated["health"]["transition"], "unchanged")
        self.payloads["/health"] = (200, [])
        recovered = self.run_window(rule, t + 180)
        self.assertTrue(recovered["diff"]["changed_any"])
        self.assertEqual(recovered["health"]["transition"], "recovery")

    def test_transport_errors_are_distinct(self):
        ctx = capabilities.Context(home=self.home, run_id=1, allowed_roots=[self.root],
                                   goal_inputs={}, max_bytes=10000, allow_network=True,
                                   web_endpoints=(self.base,))
        for exc, code, retryable in [(TimeoutError(), "timeout", True),
            (ssl.SSLCertVerificationError("untrusted"), "tls_certificate", False),
            (ConnectionRefusedError(), "network", True)]:
            with self.subTest(code=code), patch("vardnox.core.web_fetch._request", side_effect=exc):
                with self.assertRaises(capabilities.CapabilityError) as caught:
                    capabilities.execute_step(ctx, {"id": "f", "cap": "web.fetch@1", "url": self.base})
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(caught.exception.retryable, retryable)

class BytePreflightTests(P3Base):
    def test_utf8_byte_limit_with_characters_below_limit(self):
        for text, expected in [("中" * 1666 + "ab", "passed"), ("中" * 1667, "issues")]:
            with self.subTest(text_bytes=len(text.encode())):
                name = self.write_input("draft.txt", text)
                rules = {"platform": "youtube", "body_max_bytes": 5000, "title_max_chars": 100,
                         "max_media": 0, "max_media_bytes": 1, "allowed_media_types": []}
                pkg = self.run_cap("publish.package@1", {"manuscript": name,
                    "platform": "youtube", "account": "test", "manuscript_id": "M-byte",
                    "title": "title", "scheduled_local": "2027-02-01 09:30",
                    "timezone": "UTC", "rules": rules})
                pf = self.run_cap("publish.preflight@1", {"package": "step:pkg"},
                                  step_outputs={"pkg": pkg})
                self.assertEqual(pf["status"], expected, pf)
                if expected == "issues":
                    self.assertIn("exceeds_body_max_bytes", [i["code"] for i in pf["issues"]])

    def test_missing_byte_count_is_not_passed_or_cached(self):
        name = self.write_input("draft.txt", "中文")
        rules = {"platform": "youtube", "body_max_bytes": 6, "title_max_bytes": 3,
                 "max_media": 0, "max_media_bytes": 1, "allowed_media_types": []}
        pkg = self.run_cap("publish.package@1", {"manuscript": name, "platform": "youtube",
            "account": "test", "title": "中", "scheduled_local": "2027-02-01 09:30",
            "timezone": "UTC", "rules": rules})
        manifest = pkg.get("manifest", pkg)
        pf = self.run_cap("publish.preflight@1", {"package": manifest})
        self.assertEqual(pf["status"], "passed")
        legacy = dict(manifest)
        legacy.pop("body_bytes")
        unknown = self.run_cap("publish.preflight@1", {"package": legacy})
        self.assertEqual(unknown["status"], "unverified")
        self.assertIn("body_bytes_unknown", unknown["uncertainties"])
        long_title = dict(manifest, title="中文")
        exceeded = self.run_cap("publish.preflight@1", {"package": long_title})
        self.assertEqual(exceeded["status"], "issues")
        self.assertIn("exceeds_title_max_bytes", [i["code"] for i in exceeded["issues"]])
