"""web.browse@1: JavaScript-rendered page read through the controlled browser."""
import sys
import tempfile
import unittest
from pathlib import Path

from vardnox.core import capabilities
from vardnox.core.browser import load_browser_config
from vardnox.core.capabilities import CapabilityError


class BrowserPageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.stub = self.root / "mcp-stub"
        self.write_stub()
        self.browser = load_browser_config({"browser": {
            "enabled": True, "mode": "public_web", "headless": True,
            "command": str(self.stub), "navigation_timeout_seconds": 5,
            "idle_timeout_seconds": 30, "max_sites": 3, "max_pages": 5, "max_actions": 5}})

    def write_stub(self, url="http://127.0.0.1:9/page", title="动态页面",
                   body="- heading \"JS-RENDERED-42\"", status=None):
        status_line = f"- HTTP status: {status} Status\n" if status else ""
        navigate = ("### Page\n- Page URL: " + url + "\n- Page Title: " + title + "\n"
                    + status_line + "### Snapshot r1\n```yaml\n" + body + "\n```")
        self.stub.write_text(f"""#!{sys.executable}
import json, sys
def reply(i, text):
    print(json.dumps({{"jsonrpc": "2.0", "id": i, "result": {{"content": [{{"type": "text", "text": text}}], "isError": False}}}}), flush=True)
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("method") == "initialize":
        print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "result": {{"protocolVersion": "2025-06-18", "capabilities": {{}}, "serverInfo": {{}}}}}}), flush=True)
    elif msg.get("method") == "tools/call":
        reply(msg["id"], {navigate!r})
""", encoding="utf-8")
        self.stub.chmod(0o700)

    def ctx(self, **kwargs):
        params = dict(home=self.home, run_id=1, allowed_roots=[self.root], goal_inputs={},
                      max_bytes=100000, allow_network=True, web_endpoints=("http://127.0.0.1:9",),
                      browser=self.browser)
        params.update(kwargs)
        return capabilities.Context(**params)

    def run_browse(self, url="http://127.0.0.1:9/page", **kwargs):
        return capabilities.execute_step(self.ctx(**kwargs),
                                         {"id": "b", "cap": "web.browse@1", "url": url})

    def test_rendered_page_is_returned(self):
        out = self.run_browse()
        self.assertEqual(out["title"], "动态页面")
        self.assertIn("JS-RENDERED-42", out["text"])
        self.assertTrue(out["rendered"])
        self.assertEqual(out["source_ref"], "http://127.0.0.1:9/page")
        self.assertEqual(out["status"], 200)

    def test_requires_network_opt_in_and_browser(self):
        with self.assertRaises(CapabilityError) as caught:
            self.run_browse(allow_network=False)
        self.assertEqual(caught.exception.code, "network_not_allowed")
        with self.assertRaises(CapabilityError) as caught:
            self.run_browse(browser=None)
        self.assertEqual(caught.exception.code, "browser_unavailable")
        disabled = load_browser_config({"browser": {"enabled": False}})
        with self.assertRaises(CapabilityError) as caught:
            self.run_browse(browser=disabled)
        self.assertEqual(caught.exception.code, "browser_unavailable")

    def test_unapproved_url_rejected_before_browser_starts(self):
        with self.assertRaises(CapabilityError) as caught:
            self.run_browse(url="http://127.0.0.1:9/page", web_endpoints=())
        self.assertEqual(caught.exception.code, "https_required")

    def test_http_error_maps_to_capability_error(self):
        self.write_stub(status=404, body="- text \"not found\"")
        with self.assertRaises(CapabilityError) as caught:
            self.run_browse()
        self.assertEqual(caught.exception.code, "not_found")


if __name__ == "__main__":
    unittest.main()
