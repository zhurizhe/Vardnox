"""Read-only test specification for the historical UTF-8 preflight defect.

Run only on reviewed historical files or inside the future test sandbox.
The working directory contains the four approved source files. No Git access.
"""

import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest


ROOT = Path.cwd()
sys.path.insert(0, str(ROOT))
from vardnox.core import capabilities, publish  # register handlers first

if Path(publish.__file__).resolve() != ROOT / "vardnox/core/publish.py":
    raise RuntimeError("wrong source tree")


class Preflight(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.ctx = SimpleNamespace(home=Path(home.name))

    def check(self, body, rules, *, title="A", legacy=False):
        raw = body.encode("utf-8")
        package = dict(platform="sample", manuscript_id="one", title=title,
                       body_chars=len(body), body_sha256=hashlib.sha256(raw).hexdigest())
        if not legacy:
            package["body_bytes"] = len(raw)
        try:
            result = capabilities.HANDLERS["publish.preflight@1"](self.ctx, {"package": package, "rules": rules})
        except capabilities.CapabilityError as exc:
            self.fail(f"unexpected capability error: {exc.code}")
        self.assertEqual(result["write_permit"], "none")
        self.assertIs(result["remote_draft_created"], False)
        return result

    def test_reproduce(self):
        result = self.check("汉a", {"body_max_bytes": 3})
        self.assertEqual(result["status"], "issues")
        self.assertEqual(result["issues"], [
            {"field": "body", "code": "exceeds_body_max_bytes", "actual": 4, "limit": 3}
        ])

    def test_equal_then_missing_then_repeat(self):
        limits = {"body_max_bytes": 4}
        first = self.check("汉a", limits)
        self.assertEqual(first["status"], "passed")
        self.assertNotIn("max_chars_unknown", first["uncertainties"])
        missing = self.check("汉a", limits, legacy=True)
        self.assertNotEqual(first["snapshot_digest"], missing["snapshot_digest"])
        self.assertEqual(missing["status"], "unverified")
        self.assertIn("body_bytes_unknown", missing["uncertainties"])
        again = self.check("汉a", limits, legacy=True)
        self.assertIs(again["idempotent"], True)
        self.assertEqual(again["id"], missing["id"])
        self.assertEqual(again["status"], "unverified")
        ledger = json.loads((self.ctx.home / "runtime/publish/ledger.json").read_text())
        self.assertEqual(len(ledger["verifications"]), 2)

    def test_title_and_ascii(self):
        limits = {"title_max_bytes": 3, "body_max_bytes": 3}
        self.assertEqual(self.check("abc", limits, title="文")["status"], "passed")
        over = self.check("abc", limits, title="🙂")
        self.assertEqual(over["status"], "issues")
        self.assertEqual(over["issues"], [
            {"field": "title", "code": "exceeds_title_max_bytes", "actual": 4, "limit": 3}
        ])

    def test_character_rule_unchanged(self):
        self.assertEqual(self.check("汉a", {"max_chars": 2})["status"], "passed")
        over = self.check("汉a", {"max_chars": 1})
        self.assertEqual(over["status"], "issues")
        self.assertEqual(over["issues"], [
            {"field": "body", "code": "exceeds_max_chars", "actual": 2, "limit": 1}
        ])

    def test_invalid_limit(self):
        for bad in (0, -1, True, "3"):
            with self.subTest(limit=bad):
                with self.assertRaises(capabilities.CapabilityError) as caught:
                    capabilities.HANDLERS["publish.preflight@1"](self.ctx, {
                        "package": {"platform": "sample", "body_sha256": "a" * 64,
                                    "body_bytes": 1},
                        "rules": {"body_max_bytes": bad},
                    })
                self.assertEqual(caught.exception.code, "invalid_rules")
        self.assertFalse((self.ctx.home / "runtime/publish/ledger.json").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
