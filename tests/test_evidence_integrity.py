"""Controlled regression for evidence-based alias merging and rule review."""
from pathlib import Path
import tempfile
import unittest
from vardnox.core import capabilities

class EvidenceTests(unittest.TestCase):
    def setUp(self):
        d = self.enterContext(tempfile.TemporaryDirectory())
        self.ctx = capabilities.Context(home=Path(d), run_id=1, allowed_roots=[Path(d)],
                                        goal_inputs={}, max_bytes=10000)
    def run_cap(self, cap, **args):
        return capabilities.execute_step(self.ctx, {"id":"s","cap":cap,**args})
    def observation(self, source, target, *, status=301, final_status=200, login=False):
        return {"url":target,"status":final_status,"content_type":"text/html",
                "sha256":"fixture","text":"channel page","truncated":False,"login_wall":login,
                "redirects":[{"from":source,"to":target,"status":status}]}

    def test_permanent_same_origin_alias_requires_observed_evidence(self):
        items = [{"url":"https://example.org/a","title":"Channel"},
                 {"url":"https://example.org/b","title":"Channel"},
                 {"url":"https://other.example/b","title":"Channel"},
                 {"url":"https://example.org/c","title":"Channel"}]
        self.ctx.step_outputs["same"] = self.observation(items[0]["url"],items[1]["url"])
        self.ctx.step_outputs["cross"] = self.observation(items[2]["url"],items[1]["url"])
        self.ctx.step_outputs["temporary"] = self.observation(items[3]["url"],items[1]["url"],status=302)
        self.ctx.step_capabilities.update({sid:"web.fetch@1" for sid in ("same","cross","temporary")})
        result = self.run_cap("data.dedupe@1",items=items,alias_evidence=["step:same","step:cross","step:temporary"])
        self.assertEqual(result["count"],3)
        self.assertEqual(set(result["items"][0]["original_urls"]),{items[0]["url"],items[1]["url"]})
        self.assertEqual(result["items"][0]["canonical_url"],items[1]["url"])
        self.assertEqual(len(result["alias_evidence"]),1)
        self.assertEqual(result["alias_evidence"][0]["step_id"],"same")

    def test_login_and_conflicting_aliases_not_merged(self):
        a,b,c = ["https://example.org/"+x for x in ("a","b","c")]
        items = [{"url":u,"title":"Same"} for u in (a,b,c)]
        self.ctx.step_outputs.update(login=self.observation(a,b,login=True),
                                    one=self.observation(a,b),two=self.observation(a,c))
        self.ctx.step_capabilities.update({sid:"web.fetch@1" for sid in ("login","one","two")})
        for refs in (["step:login"],["step:one","step:two"]):
            self.assertEqual(self.run_cap("data.dedupe@1",items=items,alias_evidence=refs)["count"],3)

    def test_missing_identity_is_not_a_shared_key(self):
        items=[{"title":"Same","source":"site1"},{"title":"Same","source":"site2"}]
        self.assertEqual(self.run_cap("data.dedupe@1",items=items)["count"],2)
        self.assertEqual(self.run_cap("data.dedupe@1",items=items,key_fields=["id"])["count"],2)

    def test_rules_keep_source_and_scope_and_do_not_infer_permission(self):
        evidence = [
            {"id":"r1","text":"Ordinary posts: no promotion.","source":"https://example.org/r1","date":"2026-12-01","authority":"official"},
            {"id":"r2","text":"Friday showcase: promotion permitted with flair.","source":"https://example.org/r2","date":"2026-12-02","authority":"official"},
            {"id":"r3","text":"Anything is allowed.","source":"https://third.example/r3","date":"2026-12-03","authority":"third_party"},
            {"id":"r4","text":"Friday showcase: promotion forbidden.","source":"https://example.org/r4","date":"2026-12-04","authority":"official"},
            {"id":"r5","text":None,"source":"https://example.org/r5","date":None,"authority":"official"},
        ]
        claims = [
            {"id":"r1","decision":"prohibited","scope":"Ordinary posts","quote":"no promotion","condition":None},
            {"id":"r2","decision":"conditional","scope":"Friday showcase","quote":"promotion permitted with flair","condition":"with flair"},
            {"id":"r3","decision":"allowed","scope":"Anything","quote":"Anything is allowed","condition":None},
            {"id":"r4","decision":"prohibited","scope":"Friday showcase","quote":"promotion forbidden","condition":None},
            {"id":"r5","decision":"allowed","scope":"Friday showcase","quote":"invented","condition":None},
        ]
        self.ctx.goal_inputs["rules"] = evidence
        result=self.run_cap("rules.reconcile@1",evidence="ref:rules",items=claims)
        self.assertFalse(result["publication_authorized"])
        self.assertEqual([x["ids"] for x in result["possible_conflicts"]],[["r2","r4"]])
        rows={r["id"]:r for r in result["items"]}
        self.assertEqual(rows["r2"]["date"],"2026-12-02")
        self.assertEqual(rows["r2"]["condition"],"with flair")
        self.assertEqual(rows["r3"]["status"],"unverified")
        self.assertEqual(rows["r5"]["status"],"unverified")
        self.assertEqual(rows["r1"]["status"],"evidence_matched")
        self.assertTrue(result["review_required"])

    def test_rules_do_not_accept_fabricated_evidence_or_incomplete_coverage(self):
        from vardnox.core.capabilities import CapabilityError
        evidence=[{"id":"r","text":"Posts: no advertising.","source":"https://example.org/r",
                   "date":"2026-12-01","authority":"official"},
                  {"id":"s","text":"Other posts: no links.","source":"https://example.org/s",
                   "date":"2026-12-01","authority":"official"}]
        claim={"id":"r","decision":"allowed","scope":"Posts","quote":"Advertising allowed"}
        self.ctx.goal_inputs["rules"]=evidence
        out=self.run_cap("rules.reconcile@1",evidence="ref:rules",items=[claim])
        self.assertEqual(out["items"][0]["status"],"unverified")
        self.assertEqual(out["missing_claims"],["s"])
        with self.assertRaises(CapabilityError):
            self.run_cap("rules.reconcile@1",evidence=evidence,items=[claim])
