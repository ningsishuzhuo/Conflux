import hashlib
import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from conflux_events import _record_actual_costs, event
from conflux_routing import remaining, select, trend_assessment
from conflux_state import Reason, fingerprint, initial, mutate, reason

ROOT = Path(__file__).resolve().parents[1]
FUTURE = 4000000000


def card(**kw):
    base = dict(goal="g", inputs="i", output="o", evidence="e", risk="low",
                permission="read", deps=[], role="make", domain="code", difficulty="M")
    return dict(base, **kw)


def done(attempt="a1", target="t1", pool="p", actual=0):
    return dict(attempt=attempt, target=target, pool=pool, action="make",
                result="done", reserve=1, actual=actual, start=0, epoch=1)


class T2Regressions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        patcher = patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "ORCA_AGENT_SESSION_ID": "", "CONFLUX_COORD_HANDLE": ""})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CONFLUX_ROUTING", None)

    def state(self, nodes, budget=None):
        request = dict(project="demo", task="test", run="r1", confirmed=True,
                       owner="coord", nodes=nodes, decisions=[], next="make",
                       title="test", contract="test", budget=budget or {"p": 20},
                       qualifications=[])
        return initial(request)

    def intent_q(self, node, attempt="b1", target="t2", reserve=1, pools=None, **kw):
        return dict(node=node, action="make", attempt=attempt, target=target,
                    pool="p", reserve=reserve, authorized=True,
                    pools=pools or {"p": dict(balance=10, closing=1, expires=FUTURE)}, **kw)

    # --- unlock validation at freeze -------------------------------------
    def test_unlock_receipt_constraints(self):
        up = card()
        s = self.state({"a": up, "b": card(deps=["a"], unlock="receipt")})
        self.assertEqual(s["nodes"]["b"]["card"]["unlock"], "receipt")
        for nodes, label in [
            ({"a": up, "b": card(deps=["a"], unlock="bogus")}, "bad enum"),
            ({"a": up, "b": card(deps=["a"], unlock="receipt", role="review",
                                 permission="write")}, "review write downstream"),
            ({"a": card(risk="high"), "b": card(deps=["a"], unlock="receipt",
                                                permission="write")}, "high+write"),
        ]:
            with self.subTest(label=label):
                with self.assertRaises(Reason) as error:
                    self.state(nodes)
                self.assertEqual(reason(error.exception), "invalid_field:nodes.unlock")

    def test_source_validation(self):
        for source, code in [
            ("x", "invalid_field:nodes.source"),
            ({"kind": "bogus", "url": "u"}, "invalid_field:nodes.source.kind"),
            ({"kind": "remote-pr"}, "invalid_field:nodes.source.url"),
            ({"kind": "remote-pr", "url": "u", "headSha": "abc"},
             "invalid_field:nodes.source.headSha"),
        ]:
            with self.subTest(code=code):
                with self.assertRaises(Reason) as error:
                    self.state({"a": card(role="review", source=source)})
                self.assertEqual(reason(error.exception), code)
        ok = self.state({"a": card(role="review", permission="read",
                                   source={"kind": "remote-pr", "url": "https://x/pr/1",
                                           "headSha": "a" * 40})})
        self.assertEqual(ok["nodes"]["a"]["card"]["source"]["kind"], "remote-pr")

    # --- detailed error codes ---------------------------------------------
    def test_actual_field_codes(self):
        for q, code in [({"actual": True}, "invalid_field:actual"),
                        ({"actual": -1}, "invalid_field:actual"),
                        ({"coordActual": "x"}, "invalid_field:coordActual"),
                        ({"execActual": float("nan")}, "invalid_field:execActual")]:
            with self.subTest(code=code):
                with self.assertRaises(Reason) as error:
                    _record_actual_costs({}, q)
                self.assertEqual(reason(error.exception), code)

    def test_intent_dep_codes(self):
        s = self.state({"a": card(), "b": card(deps=["a"], unlock="receipt"),
                        "c": card(deps=["a"])})
        s["nodes"]["a"]["attempts"] = [dict(done(), result="unknown")]
        with self.assertRaises(Reason) as error:
            event("intent", s, self.intent_q("b"), {"x": s})
        self.assertEqual(reason(error.exception), "dep_not_done:a")
        with self.assertRaises(Reason) as error:
            event("intent", s, self.intent_q("c", attempt="c1", target="t3"), {"x": s})
        self.assertEqual(reason(error.exception), "dep_not_accepted:a")
        s["nodes"]["a"]["attempts"] = [done()]
        event("intent", s, self.intent_q("b"), {"x": s})
        self.assertEqual(s["nodes"]["b"]["attempts"][-1]["attempt"], "b1")

    def test_accept_codes_and_receipt_unlock_skips_dep_accept(self):
        s = self.state({"a": card(), "b": card(deps=["a"], unlock="receipt")})
        s["nodes"]["a"]["attempts"] = [done()]
        s["nodes"]["b"]["attempts"] = [done(attempt="b1", target="t2")]
        base = dict(node="b", state="passed", review="APPROVE", independent=True,
                    evidence="ok")
        with self.assertRaises(Reason) as error:
            event("accept", s, dict(base, screen=False), {"x": s})
        self.assertEqual(reason(error.exception), "accept_screen_required")
        event("accept", s, dict(base, screen=True), {"x": s})
        self.assertEqual(s["nodes"]["b"]["acceptance"], "passed")
        empty = self.state({"a": card()})
        with self.assertRaises(Reason) as error:
            event("accept", empty, dict(node="a", state="passed", evidence="ok"), {})
        self.assertEqual(reason(error.exception), "attempt_not_done")

    def test_rework_not_confirmed_code(self):
        s = self.state({"a": card()})
        s["nodes"]["a"]["attempts"] = [done()]
        s["nodes"]["a"]["acceptance"] = "returned"
        with self.assertRaises(Reason) as error:
            event("intent", s, self.intent_q("a", attempt="a2", target="t9"), {"x": s})
        self.assertEqual(reason(error.exception), "rework_not_confirmed")

    def test_external_ref_stored_and_validated(self):
        s = self.state({"a": card(role="review")})
        s["nodes"]["a"]["attempts"] = [done()]
        bad = dict(node="a", state="passed", screen=True, review="APPROVE",
                   independent=True, evidence="ok",
                   externalRef={"url": "https://x/pr/1", "headSha": "abc"})
        with self.assertRaises(Reason) as error:
            event("accept", s, bad, {"x": s})
        self.assertEqual(reason(error.exception), "invalid_field:externalRef.headSha")
        good = dict(bad, externalRef={"url": "https://x/pr/1", "headSha": "b" * 40})
        event("accept", s, good, {"x": s})
        self.assertEqual(s["nodes"]["a"]["reviews"][-1]["externalRef"],
                         {"url": "https://x/pr/1", "headSha": "b" * 40})

    # --- fingerprint split + mutate exemptions -----------------------------
    def test_spec_fingerprint_allows_symlink_artifact_does_not(self):
        target = self.home / "real.txt"
        target.write_text("data", encoding="utf-8")
        link = self.home / "link.txt"
        link.symlink_to(target)
        expect = hashlib.sha256(b"data").hexdigest()
        self.assertEqual(fingerprint(str(link), spec=True), expect)
        with self.assertRaises(Reason) as error:
            fingerprint(str(link))
        self.assertTrue(reason(error.exception).startswith(
            "artifact_fingerprint_mismatch:"), reason(error.exception))
        with self.assertRaises(Reason) as error:
            fingerprint(str(self.home / "missing.txt"), spec=True)
        self.assertEqual(reason(error.exception), "spec_fingerprint_mismatch")

    def _write_q(self, s, **kw):
        return dict(owner=s["owner"], epoch=s["epoch"], version=s["version"], **kw)

    def test_mutate_intent_untrack_exemption_records_skips(self):
        art = self.home / "art.txt"
        art.write_text("v1", encoding="utf-8")
        s = self.state({"a": card()})
        s["artifacts"][str(art)] = fingerprint(str(art))
        art.write_text("v2", encoding="utf-8")
        with self.assertRaises(Reason) as error:
            mutate("intent", s, self._write_q(s, **self.intent_q("a")), {"x": s})
        self.assertTrue(reason(error.exception).startswith("artifact_fingerprint_mismatch"))
        mutate("intent", s, self._write_q(s, untrackFiles=[str(art)],
                                          **self.intent_q("a")), {"x": s})
        self.assertEqual(s["nodes"]["a"]["attempts"][-1]["artifactSkips"], [str(art)])

    def test_mutate_remote_pr_auto_exemption(self):
        art = self.home / "art.txt"
        art.write_text("v1", encoding="utf-8")
        s = self.state({"a": card(role="review", permission="read",
                                  source={"kind": "remote-pr", "url": "https://x/pr/1"})})
        s["artifacts"][str(art)] = fingerprint(str(art))
        art.write_text("v2", encoding="utf-8")
        mutate("intent", s, self._write_q(s, **self.intent_q("a", attempt="r1")), {"x": s})
        self.assertEqual(s["nodes"]["a"]["attempts"][-1]["artifactSkips"], [str(art)])

    def test_mutate_receipt_not_self_locked_by_changed_artifact(self):
        art = self.home / "art.txt"
        art.write_text("v1", encoding="utf-8")
        s = self.state({"a": card()})
        s["artifacts"][str(art)] = fingerprint(str(art))
        art.write_text("v2", encoding="utf-8")
        s["nodes"]["a"]["attempts"] = [dict(done(), result="unknown")]
        q = self._write_q(s, node="a", attempt="a1", dispatch="d1", message="m1",
                          result="done", evidence="ok", stopped=True, actual=0)
        mutate("receipt", s, q, {"x": s})
        self.assertEqual(s["nodes"]["a"]["attempts"][-1]["result"], "done")

    # --- unmetered + rejects ----------------------------------------------
    def test_unmetered_remaining_inf_and_trend_unknown(self):
        p = {"unmetered": True, "expires": FUTURE}
        self.assertEqual(remaining("p", p, {}, now=1000), float("inf"))
        info = trend_assessment(p, 10, 1000)
        self.assertFalse(info["credible"])
        self.assertEqual(info["tag"], "未知保守")
        credible_looking = dict(p, capacity=100, windowSeconds=3600, burnRate=999,
                                burnTrusted=True, burnMeasured=True, burnUnit="usd",
                                unit="usd", currency="usd")
        self.assertFalse(trend_assessment(credible_looking, 10, 1000)["credible"])

    def test_unmetered_intent_still_enforces_frozen_budget(self):
        s = self.state({"a": card(), "b": card(deps=["a"], unlock="receipt")},
                       budget={"p": 5})
        s["nodes"]["a"]["attempts"] = [done(actual=4)]
        pools = {"p": {"unmetered": True, "expires": FUTURE}}
        with self.assertRaises(Reason):
            event("intent", s, self.intent_q("b", reserve=2, pools=pools), {"x": s})
        event("intent", s, self.intent_q("b", reserve=1, pools=pools), {"x": s})

    def test_select_rejected_counts_on_stderr(self):
        spec = self.home / "spec.txt"
        spec.write_text("task", encoding="utf-8")
        s = self.state({"a": card()}, budget={"p": 20})
        s["qualifications"] = [dict(route=["bogus", "default", "bogus"], pool="p",
                                    channel="one", available=True, allowed=True,
                                    local=True, tools=[], ability=["make", "code", "M"],
                                    permissions=["read"], risks=["low"], cost=1,
                                    seconds=5, quality=1)]
        q = dict(node="a", action="make", target="out", spec=str(spec),
                 authorized=True, pools={"p": dict(balance=10, closing=1, expires=FUTURE)})
        err = io.StringIO()
        with patch.dict(os.environ, {"CONFLUX_POLICY": str(ROOT / "policy.json")}), \
                redirect_stderr(err):
            with self.assertRaises(Reason) as error:
                select(s, q, {"x": s})
        self.assertEqual(reason(error.exception), "no_eligible_candidate")
        self.assertIn("rejected=route:1", err.getvalue())


if __name__ == "__main__":
    unittest.main()
