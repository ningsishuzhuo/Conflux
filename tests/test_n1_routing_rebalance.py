"""N1 routing rebalance: dsh widening, auto trust, ratio gate, failure failover, quick review guidance."""
import json
import os
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import conflux_routing
from conflux_adapter import check_channel, default_pool_allowed
from conflux_events import event, parse_worker_show, pull_sync
from conflux_quick import _policy_gate, _review_pool_warning, build_freeze
from conflux_routing import default_candidates, failure_streak, select
from conflux_state import Reason, initial, ready_nodes, reason

ROOT = Path(__file__).resolve().parents[1]
FUTURE = 4000000000
NO_SESSION = {"ORCA_AGENT_SESSION_ID": "", "CONFLUX_COORD_HANDLE": ""}


def _card(**kw):
    base = dict(goal="g", inputs="i", output="o", evidence="e", risk="low",
                permission="read", deps=[], role="make", domain="code", difficulty="M")
    return dict(base, **kw)


def _attempt(aid, result="failed", agent="dsh", **kw):
    a = dict(attempt=aid, action="make", target="t-" + aid, pool="dsh", reserve=1,
             start=0, epoch=1, result=result,
             plan=dict(requested=dict(agent=agent, profile="default", model="default")))
    return dict(a, **kw)


def _state(nodes, **kw):
    q = dict(project="p", task="t", run="r", confirmed=True, owner="one",
             contract="c", nodes=nodes, decisions=[], next="make", title="d",
             budget={"p": 20}, qualifications=[])
    q.update(kw)
    return initial(q)


class DshChannelTests(unittest.TestCase):
    POLICY = dict(agent="dsh", profile="default", model="default",
                  billing="low_cost", keep_open_default=False)

    def _check(self, role, risk, candidate=None, directive=None, permission="read"):
        card = dict(_card(role=role, risk=risk, permission=permission))
        return check_channel("dsh", "default", None, None, card,
                             candidate if candidate is not None else {"poolQualified": True},
                             self.POLICY, lambda: True, {}, user_directive=directive)

    def test_without_directive_allows_roles_and_low_medium_risk(self):
        for role in ("research", "verify", "make", "design"):
            for risk in ("low", "medium"):
                with self.subTest(role=role, risk=risk):
                    self.assertEqual(self._check(role, risk), (True, None))
                    self.assertEqual(self._check(role, risk, directive="use dsh"), (True, None))

    def test_without_directive_keeps_bans_and_pool_qualified(self):
        for role in ("review", "operate", "coordinate"):
            with self.subTest(role=role):
                self.assertEqual(self._check(role, "low"), (False, "dsh_role_or_risk"))
        self.assertEqual(self._check("make", "high"), (False, "dsh_role_or_risk"))
        self.assertEqual(self._check("make", "low", candidate={}), (False, "dsh_unqualified"))
        self.assertEqual(self._check("make", "low", candidate={"poolQualified": False}),
                         (False, "dsh_unqualified"))

    def test_default_auto_enumeration_stays_research_verify_low_read(self):
        pools = {"dsh": dict(agent="dsh", available=True, cost=1, seconds=5,
                             poolQualified=True)}
        policy = {("dsh", "default", "default"): self.POLICY}
        for role in ("research", "verify"):
            card = _card(role=role, risk="low", permission="read")
            self.assertTrue(default_pool_allowed("dsh", card, pools["dsh"])[0])
        for role in ("make", "design"):
            card = _card(role=role, risk="low", permission="read")
            self.assertFalse(default_pool_allowed("dsh", card, pools["dsh"])[0])
            self.assertEqual(default_candidates(card, pools, policy), [])
        self.assertEqual(default_candidates(_card(risk="medium"), pools, policy), [])


class AutoQualificationTrustTests(unittest.TestCase):
    def test_policy_trusted_dsh_gets_pool_qualified(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy = root / "policy.json"
            policy.write_text(json.dumps({"routes": [
                dict(agent="dsh", profile="default", model="default",
                     billing="low_cost", keep_open_default=False),
                dict(agent="codex", profile="default", model="default",
                     billing="subscription", keep_open_default=False),
                dict(agent="claude", profile="default", model="default",
                     billing="paid", keep_open_default=False),
            ]}), encoding="utf-8")
            with patch.dict(os.environ, {"HOME": str(root), "USERPROFILE": str(root),
                                         "CONFLUX_POLICY": str(policy), **NO_SESSION}):
                state = initial(dict(project="p", task="t", run="r", confirmed=True,
                                     owner="one", contract="c",
                                     nodes={"make": _card(permission="write")},
                                     decisions=[], next="make", title="d",
                                     budget={"dsh": 100, "codex": 100}))
        dsh = [c for c in state["qualifications"] if c["route"][0] == "dsh"]
        self.assertTrue(dsh)
        self.assertTrue(all(c.get("poolQualified") is True for c in dsh))
        codex = [c for c in state["qualifications"] if c["route"][0] == "codex"]
        self.assertTrue(codex)
        self.assertFalse(any(c.get("poolQualified") is True for c in codex))
        self.assertFalse(any(c["route"][0] == "claude" for c in state["qualifications"]))


class RatioGateTests(unittest.TestCase):
    NOW = "2026-11-26T10:00:00Z"

    def _gate(self, codex_tokens, agy_tokens, ratio=None):
        from datetime import datetime, timezone
        from conflux_token_gate import token_gate
        from conflux_usage import utc
        now = datetime(2026, 11, 26, 10, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brain, logs, sessions = (root / n for n in ("brain", "logs", "sessions"))
            for path in (brain, logs, sessions):
                path.mkdir()
            transcript = brain / "a/.system_generated/logs/transcript.jsonl"
            transcript.parent.mkdir(parents=True)
            transcript.write_text(json.dumps({
                "type": "PLANNER_RESPONSE", "created_at": self.NOW,
                "input_tokens": agy_tokens, "output_tokens": 0}), encoding="utf-8")
            (sessions / "one.jsonl").write_text(json.dumps({
                "timestamp": self.NOW,
                "payload": {"type": "token_count", "info": {
                    "total_token_usage": {"input_tokens": codex_tokens, "output_tokens": 0}}}
            }), encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if k != "CONFLUX_AGY_CODEX_RATIO"}
            if ratio is not None:
                env["CONFLUX_AGY_CODEX_RATIO"] = ratio
            with patch.dict(os.environ, env, clear=True):
                return token_gate([brain], [logs], sessions, now, utc)["agy_allowed_next"]

    def test_default_ratio_is_point_six_strict(self):
        self.assertTrue(self._gate(100, 59))
        self.assertFalse(self._gate(100, 60))
        self.assertFalse(self._gate(100, 61))

    def test_env_ratio_override_and_invalid_fallback(self):
        self.assertTrue(self._gate(100, 49, "0.5"))
        self.assertFalse(self._gate(100, 50, "0.5"))
        self.assertFalse(self._gate(100, 60, "bad"))
        self.assertFalse(self._gate(100, 60, "nan"))


class FailureLoopTests(unittest.TestCase):
    def _runner(self, state="failed", body="dsh worker failed"):
        def run(cmd, capture_output=True, text=True, timeout=15):
            if "inbox" in cmd:
                return types.SimpleNamespace(returncode=0, stdout='{"messages": []}')
            dispatch = cmd[cmd.index("--dispatch") + 1]
            payload = {"ok": True, "result": {"dispatchId": dispatch, "state": state,
                                              "liveness": "exited", "body": body}}
            return types.SimpleNamespace(returncode=0, stdout=json.dumps(payload))
        return run

    def test_parse_worker_show_marks_failed(self):
        parsed = parse_worker_show({"result": {"dispatchId": "ctx-1", "state": "failed"}}, "ctx-1")
        self.assertFalse(parsed["succeeded"])
        self.assertTrue(parsed["failed"])
        running = parse_worker_show({"result": {"dispatchId": "ctx-1", "state": "running"}}, "ctx-1")
        self.assertFalse(running["succeeded"])
        self.assertFalse(running["failed"])

    def test_pull_sync_records_failed_attempt(self):
        s = _state({"a": _card()})
        s["nodes"]["a"]["attempts"] = [_attempt("a1", result="unknown", dispatch="ctx-a")]
        synced = pull_sync(s, runner=self._runner())
        self.assertEqual(synced, ["ctx-a"])
        attempt = s["nodes"]["a"]["attempts"][0]
        self.assertEqual(attempt["result"], "failed")
        self.assertIs(attempt["stopped"], True)
        self.assertEqual(attempt["failureState"], "failed")

    def test_next_allows_failed_redispatch_on_same_target(self):
        s = _state({"a": _card()})
        s["nodes"]["a"]["attempts"] = [_attempt("a1", result="failed", target="t-auto")]
        self.assertIn("a", ready_nodes(s))
        q = dict(node="a", action="make", attempt="a2", target="t-auto",
                 pool="p", reserve=1, authorized=True,
                 pools={"p": dict(balance=10, closing=1, expires=FUTURE)},
                 plan=dict(requested=dict(agent="codex", profile="default", model="default"),
                           route=dict(agent="codex", profile="default", model="default")))
        event("intent", s, q, {"x": s})
        self.assertEqual(s["nodes"]["a"]["attempts"][-1]["attempt"], "a2")
        self.assertEqual(s["nodes"]["a"]["attempts"][-1]["result"], "unknown")

    def test_operate_failure_not_auto_redispatched(self):
        s = _state({"a": _card(role="operate")})
        s["nodes"]["a"]["attempts"] = [_attempt("a1", result="failed", action="operate")]
        self.assertNotIn("a", ready_nodes(s))


class FailureSelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        patcher = patch.dict(os.environ, {
            "HOME": str(self.root), "USERPROFILE": str(self.root), **NO_SESSION})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CONFLUX_ROUTING", None)
        self.policy = self.root / "policy.json"
        self.policy.write_text(json.dumps({"routes": [
            dict(agent="dsh", profile="default", model="example",
                 billing="low_cost", keep_open_default=False),
            dict(agent="codex", profile="default", model="example",
                 billing="subscription", keep_open_default=False),
        ]}), encoding="utf-8")
        self.spec = self.root / "spec.txt"
        self.spec.write_text("task", encoding="utf-8")

    def _select(self, failed_attempts):
        s = _state({"a": _card(permission="write", risk="low")},
                   budget={"dsh": 100, "codex": 100}, protocol="2.3")
        s["nodes"]["a"]["attempts"] = list(failed_attempts)
        cand = lambda agent, pool, cost: dict(
            route=[agent, "default", "example"], pool=pool, channel=pool,
            allowed=True, available=True, local=True, poolQualified=(agent == "dsh"),
            ability=["make", "code", "M"], tools=[], permissions=["read", "write"],
            risks=["low", "medium"], cost=cost, seconds=5, quality=1)
        s["qualifications"] = [cand("dsh", "dsh", 1), cand("codex", "codex", 2)]
        q = dict(node="a", action="make", target="out", spec=str(self.spec),
                 authorized=True,
                 pools={"dsh": dict(balance=100, closing=0, expires=FUTURE),
                        "codex": dict(balance=100, closing=0, expires=FUTURE)})
        with patch.dict(os.environ, {"CONFLUX_POLICY": str(self.policy)}), \
                patch.object(conflux_routing, "verify_candidate_catalog",
                             return_value=(True, "example", None)):
            select(s, q, {"x": s})
        return q

    def test_two_consecutive_dsh_failures_switch_to_codex(self):
        q = self._select([_attempt("a1"), _attempt("a2")])
        self.assertEqual(q["plan"]["route"]["agent"], "codex")
        self.assertIn("连败降级", q["plan"]["reason"])

    def test_single_failure_keeps_dsh(self):
        q = self._select([_attempt("a1")])
        self.assertEqual(q["plan"]["route"]["agent"], "dsh")

    def test_failure_streak_counts_same_agent_consecutively(self):
        node = {"attempts": [_attempt("a1"), _attempt("a2"),
                             _attempt("b1", agent="codex")]}
        self.assertEqual(failure_streak(node, _card(), "dsh"), 2)
        node["attempts"].append(_attempt("a3"))
        self.assertEqual(failure_streak(node, _card(), "dsh"), 3)
        node["attempts"].append(_attempt("a4", result="done"))
        self.assertEqual(failure_streak(node, _card(), "dsh"), 0)


class QuickReviewGuidanceTests(unittest.TestCase):
    def test_no_measurement_dsh_only_quick_exposes_review_guidance(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy = root / "policy.json"
            policy.write_text(json.dumps({"routes": [
                dict(agent="dsh", profile="default", model="default",
                     billing="low_cost", keep_open_default=False),
                dict(agent="codex", profile="default", model="default",
                     billing="subscription", keep_open_default=False),
            ]}), encoding="utf-8")
            env = {"HOME": str(root), "USERPROFILE": str(root),
                   "CONFLUX_POLICY": str(policy),
                   "CONFLUX_POOL_MEASUREMENTS": str(root / "missing.json"), **NO_SESSION}
            with patch.dict(os.environ, env):
                pools, quals = _policy_gate()
                freeze = build_freeze(dict(
                    project="p", task="t", goal="fix", accept="pytest", confirmed=True))
            self.assertIn("dsh", pools)
            self.assertNotIn("codex", pools)
            self.assertTrue(any("review_pool_missing" in w and "review" in w
                                for w in freeze.get("warnings", [])))
            self.assertIsNone(_review_pool_warning(
                {"dsh": 100, "codex": 100},
                [c for c in quals if c["route"][0] == "codex"]))


if __name__ == "__main__":
    unittest.main()
