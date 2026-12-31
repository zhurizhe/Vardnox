"""web.fetch@1: controlled read-only web collection for delegation steps."""
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from vardnox.core import capabilities, isolation, web_fetch
from vardnox.core.capabilities import CapabilityError
from vardnox.core.delegation import DelegationConfig, load_delegation_config

REPO = Path(__file__).resolve().parents[1]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/page.html":
            body = ("<html><head><title>测试页面</title><style>x{}</style></head>"
                    "<body><h1>Hello</h1><p>公开网页正文内容。</p>"
                    "<script>alert(1)</script></body></html>").encode("utf-8")
            self._send(200, "text/html; charset=utf-8", body)
        elif self.path == "/data.json":
            self._send(200, "application/json",
                       json.dumps({"items": [{"id": "a"}, {"id": "b"}]}).encode("utf-8"))
        elif self.path == "/binary":
            self._send(200, "application/octet-stream", b"\x00\x01\x02")
        elif self.path in ("/redirect-ok", "/alias"):
            self.send_response(301 if self.path == "/alias" else 302)
            self.send_header("Location", "/page.html")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/redirect-bad":
            self.send_response(302)
            self.send_header("Location", "http://198.18.0.3/secret")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/big":
            self._send(200, "text/plain", ("x" * (600 * 1024)).encode("utf-8"))
        elif self.path == "/links.html":
            self._send(200, "text/html; charset=utf-8",
                       ("<html><head><title>链接页</title></head><body>"
                        "<a href='/f04/missing'>broken</a>"
                        "<a href='/admin/delete?id=1'>查看详情</a>"
                        "<a href='https://other.example/x'>外部</a>"
                        "</body></html>").encode("utf-8"))
        elif self.path == "/login-wall":
            self._send(200, "text/html; charset=utf-8",
                       ("<html><head><title>请登录</title></head><body>"
                        "<p>请先登录后查看内容</p></body></html>").encode("utf-8"))
        else:
            self._send(404, "text/plain", b"not found")

    def _send(self, status, ctype, body):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class WebFetchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.port}"
        self.home = self.root / "home"
        self.home.mkdir()

    def ctx(self, allow_network=True, web_endpoints=None, max_bytes=1_000_000):
        return capabilities.Context(
            home=self.home, run_id=1, allowed_roots=[self.root], goal_inputs={},
            max_bytes=max_bytes, allow_network=allow_network,
            web_endpoints=tuple(web_endpoints if web_endpoints is not None else [self.base]))

    def run_fetch(self, url, **kwargs):
        return capabilities.execute_step(self.ctx(**kwargs),
                                         {"id": "f", "cap": "web.fetch@1", "url": url})

    def test_fetch_html_extracts_title_and_text(self):
        out = self.run_fetch(self.base + "/page.html")
        self.assertEqual(out["status"], 200)
        self.assertEqual(out["title"], "测试页面")
        self.assertIn("公开网页正文内容", out["text"])
        self.assertNotIn("<script>", out["text"])
        self.assertNotIn("alert", out["text"])
        self.assertEqual(out["source_ref"], self.base + "/page.html")
        self.assertFalse(out["truncated"])
        self.assertEqual(len(out["sha256"]), 64)
        self.assertTrue(out["fetched_at"].endswith("Z"))

    def test_fetch_json_composes_with_json_parse(self):
        ctx = self.ctx()
        fetched = capabilities.execute_step(ctx, {"id": "f", "cap": "web.fetch@1",
                                                  "url": self.base + "/data.json"})
        ctx.step_outputs["f"] = fetched
        parsed = capabilities.execute_step(ctx, {"id": "p", "cap": "json.parse@1",
                                                 "text": "step:f"})
        self.assertEqual(parsed["count"], 2)
        self.assertIn("items", fetched["text"])

    def test_network_must_be_enabled(self):
        with self.assertRaises(CapabilityError) as caught:
            self.run_fetch(self.base + "/page.html", allow_network=False)
        self.assertEqual(caught.exception.code, "network_not_allowed")

    def test_unapproved_targets_are_rejected(self):
        cases = {
            "http://127.0.0.1:9/": "https_required",
            "https://127.0.0.1/": "invalid_url",
            "https://localhost/": "invalid_url",
            "https://metadata.google.internal/": "invalid_url",
            "https://example.com:8443/": "port_not_allowed",
            "ftp://example.com/": "invalid_url",
            "https://user:pw@example.com/": "invalid_url",
        }
        for url, code in cases.items():
            with self.subTest(url=url):
                with self.assertRaises(CapabilityError) as caught:
                    self.run_fetch(url, web_endpoints=[])
                self.assertEqual(caught.exception.code, code)

    def test_private_public_resolution_rejected(self):
        # An allowlisted origin is required for private/loopback targets.
        with self.assertRaises(CapabilityError) as caught:
            self.run_fetch(self.base + "/page.html", web_endpoints=[])
        self.assertEqual(caught.exception.code, "https_required")
        with self.assertRaises(CapabilityError) as caught:
            self.run_fetch("http://10.0.0.5/x", web_endpoints=[])
        self.assertEqual(caught.exception.code, "https_required")

    def test_redirects_followed_only_to_allowed_targets(self):
        out = self.run_fetch(self.base + "/redirect-ok")
        self.assertEqual(out["url"], self.base + "/page.html")
        self.assertEqual(len(out["redirects"]), 1)
        with self.assertRaises(CapabilityError) as caught:
            self.run_fetch(self.base + "/redirect-bad")
        self.assertEqual(caught.exception.code, "redirect_blocked")

    def test_f09_real_permanent_redirect_and_step_provenance(self):
        ctx = self.ctx()
        observed = capabilities.execute_step(ctx, {"id":"f","cap":"web.fetch@1",
                                                    "url":self.base+"/alias"})
        ctx.step_outputs["f"] = observed
        step = {"id":"d","cap":"data.dedupe@1",
                "items":[{"url":self.base+"/alias"},{"url":self.base+"/page.html"}],
                "alias_evidence":["step:f"]}
        ctx.step_capabilities["f"] = "json.parse@1"
        self.assertEqual(capabilities.execute_step(ctx, step)["count"],2)
        ctx.step_capabilities["f"] = "web.fetch@1"
        actual = capabilities.execute_step(ctx, step)
        self.assertEqual(actual["count"],1)
        self.assertEqual(actual["alias_evidence"][0]["sha256"],observed["sha256"])
        self.assertEqual(actual["items"][0]["canonical_url"],self.base+"/page.html")

    def test_binary_and_size_limits(self):
        with self.assertRaises(CapabilityError) as caught:
            self.run_fetch(self.base + "/binary")
        self.assertEqual(caught.exception.code, "unsupported_content")
        out = self.run_fetch(self.base + "/big")
        self.assertTrue(out["truncated"])
        self.assertEqual(out["bytes"], web_fetch.MAX_RAW_BYTES)
        with self.assertRaises(CapabilityError) as caught:
            self.run_fetch(self.base + "/big", max_bytes=1000)
        self.assertEqual(caught.exception.code, "budget_exhausted")

    def test_404_status_is_returned_as_data(self):
        out = self.run_fetch(self.base + "/missing")
        self.assertEqual(out["status"], 404)
        self.assertIn("not found", out["text"])

    def test_html_links_and_login_wall_flags(self):
        out = self.run_fetch(self.base + "/links.html")
        urls = [item["url"] for item in out["links"]]
        self.assertIn(self.base + "/f04/missing", urls)
        self.assertIn(self.base + "/admin/delete?id=1", urls)
        self.assertIn("https://other.example/x", urls)
        self.assertFalse(out["login_wall"])
        wall = self.run_fetch(self.base + "/login-wall")
        self.assertTrue(wall["login_wall"])

    def test_config_web_endpoints_validation(self):
        cfg = load_delegation_config({"delegation": {
            "enabled": True, "allowed_roots": [str(self.root)],
            "allow_network": True, "web_endpoints": [self.base + "/"]}}, self.root)
        self.assertEqual(cfg.web_endpoints, (self.base.lower(),))
        with self.assertRaises(ValueError):
            load_delegation_config({"delegation": {"web_endpoints": ["not-a-url"]}}, self.root)
        with self.assertRaises(ValueError):
            load_delegation_config({"delegation": {"web_endpoints": ["https://x.test/path"]}},
                                   self.root)

    def test_isolated_step_receives_web_endpoints(self):
        step_home = self.root / "step"
        step_home.mkdir()
        scratch = self.root / "scratch"
        scratch.mkdir()
        launcher = self.root / "run-step"
        launcher.write_text(f'#!/bin/sh\nPYTHONPATH="{REPO}" exec "{sys.executable}" '
                            '-m vardnox step-run\n', encoding="utf-8")
        launcher.chmod(0o700)
        iso = isolation.IsolationConfig(
            enabled=True, step_launcher=(str(launcher),), model_launcher=(str(launcher),),
            step_home=str(step_home), model_scratch=str(scratch))
        output, used = isolation.run_step(
            iso, run_id=1, step={"id": "f", "cap": "web.fetch@1",
                                 "url": self.base + "/page.html"},
            goal_inputs={}, step_outputs={}, allowed_roots=[self.root], max_bytes=100000,
            allow_network=True, publish_endpoints=(), web_endpoints=(self.base,), timeout=20)
        self.assertEqual(output["title"], "测试页面")
        self.assertGreater(used, 0)


if __name__ == "__main__":
    unittest.main()
