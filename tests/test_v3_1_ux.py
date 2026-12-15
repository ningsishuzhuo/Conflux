"""V3.1 易用性：schema hint、freeze 自动 qualifications/池警告、冷却签名失效、
quick 否定子句豁免、订阅路由放行、TTL 对齐。"""
import json
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from conflux_catalog import DEFAULT_TTL, PREFLIGHT_TTL
from conflux_quick import _lane_check, _policy_gate
from conflux_state import Reason, _schema_payload, _select_once, initial

_NO_SESSION = {"ORCA_AGENT_SESSION_ID": "", "CONFLUX_COORD_HANDLE": ""}

_POLICY = {
    "routes": [
        dict(agent="codex", profile="default", model="m1", billing="low_cost",
             keep_open_default=True),
        dict(agent="antigravity", profile="default", model="m2", billing="subscription",
             keep_open_default=True),
        dict(agent="claude", profile="default", model="m3", billing="paid",
             keep_open_default=True),
    ],
    "pools": {"codex": {}, "antigravity": {}},
}


def _card(**kw):
    base = dict(goal="g", inputs="i", output="o", evidence="e", risk="low",
                permission="read", deps=[], role="make", domain="code", difficulty="M")
    return dict(base, **kw)


def _freeze_q(**kw):
    nodes = {
        "make": _card(permission="write"),
        "review": _card(role="review", deps=["make"], independent=True,
                        reviewOf="make", unlock="receipt"),
    }
    q = dict(project="p", task="t", run="r", owner="one", confirmed=True, contract="c",
             nodes=nodes, decisions=[], next="make", title="demo",
             budget={"codex": 100, "antigravity": 100})
    return dict(q, **kw)


class _EnvBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.policy_path = self.home / "policy.json"
        self.policy_path.write_text(json.dumps(_POLICY), encoding="utf-8")
        self.patches = [patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home), **_NO_SESSION})]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        os.environ.pop("CONFLUX_POLICY", None)
        os.environ.pop("CONFLUX_ROUTING", None)


class SchemaHintTests(unittest.TestCase):
    def test_target_payload_carries_hint(self):
        payload = _schema_payload("freeze")
        self.assertEqual(payload["hint"], _schema_payload(None)["ops"]["freeze"]["hint"])

    def test_target_without_hint_has_no_hint_key(self):
        self.assertNotIn("hint", _schema_payload("receipt"))


class FreezeAutoQualificationsTests(_EnvBase):
    def test_omitted_qualifications_generated_from_policy(self):
        with patch.dict(os.environ, {"CONFLUX_POLICY": str(self.policy_path)}):
            state = initial(_freeze_q())
        quals = state["qualifications"]
        self.assertTrue(quals)
        agents = {c["route"][0] for c in quals}
        self.assertEqual(agents, {"codex", "antigravity"})  # paid claude skipped
        make_quals = [c for c in quals if c["ability"] == ["make", "code", "M"]]
        self.assertTrue(all("write" in c["permissions"] for c in make_quals))
        review_quals = [c for c in quals if c["ability"] == ["review", "code", "M"]]
        self.assertTrue(review_quals)
        self.assertTrue(all(c.get("independent") is True for c in review_quals))
        self.assertNotIn("qualifications:no_static_candidates", state["warnings"])

    def test_missing_policy_keeps_empty_and_warns(self):
        state = initial(_freeze_q(budget={"main": 100}))
        self.assertEqual(state["qualifications"], [])
        self.assertIn("qualifications:no_static_candidates", state["warnings"])

    def test_unconfigured_pool_warns_not_rejects(self):
        with patch.dict(os.environ, {"CONFLUX_POLICY": str(self.policy_path)}):
            state = initial(_freeze_q(budget={"main": 100}))
        self.assertIn("unconfigured_pool:main", state["warnings"])
        with patch.dict(os.environ, {"CONFLUX_POLICY": str(self.policy_path)}):
            state = initial(_freeze_q(budget={"codex": 100, "zzz": 50}, coordPool="zzz"))
        self.assertIn("unconfigured_pool:zzz", state["warnings"])


class QuickLaneTests(_EnvBase):
    def _check(self, goal):
        _lane_check({"goal": goal}, types.SimpleNamespace())

    def test_negated_external_goals_allowed(self):
        for goal in ("不要部署到生产环境", "严禁外写", "禁止 git push", "禁止push",
                     "do not deploy to production", "never push to remote"):
            self._check(goal)

    def test_affirmative_external_goals_rejected(self):
        for goal in (
            "deploy to production after local fix",
            "本地修复后上线到生产环境",
            "加 --no-verify 并 push 到远端",
            "不要忘记 push",
            "without 测试直接上线",
            "直接push到远端",
            "不要忘记push",
            "本地改完直接deploy到线上",
        ):
            with self.assertRaises(Reason) as error:
                self._check(goal)
            self.assertEqual(error.exception.code, "lane_upgrade_required")

    def test_policy_gate_keeps_subscription_skips_paid(self):
        with patch.dict(os.environ, {"CONFLUX_POLICY": str(self.policy_path)}):
            _pools, quals = _policy_gate()
        agents = {c["route"][0] for c in quals}
        self.assertIn("antigravity", agents)
        self.assertNotIn("claude", agents)


class BlockedSignatureTests(unittest.TestCase):
    def test_progress_invalidates_blocked_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s = dict(scope="s", run="r", protocol="2.3", epoch=1, version=1,
                     nodes={"a": dict(card={}, acceptance=None, attempts=[]),
                            "b": dict(card={}, acceptance="pending", attempts=[dict(result="unknown")])})
            q = dict(node="a", pools={})
            with patch("conflux_routing.select",
                       side_effect=Reason("no_eligible_candidate")):
                with self.assertRaises(Reason) as error:
                    _select_once(s, q, {}, 0, root)
                self.assertEqual(error.exception.code, "no_eligible_candidate")
            self.assertTrue(list(root.glob("blocked-*")))
            with patch("conflux_routing.select", return_value=None):
                s["version"] += 1  # 仅版本号递增不解封
                with self.assertRaises(Reason) as error:
                    _select_once(s, q, {}, 0, root)
                self.assertEqual(error.exception.code, "dispatch_paused")
                s["nodes"]["b"]["attempts"][0]["result"] = "done"  # 其他节点完成后解封
                _select_once(s, q, {}, 0, root)
                self.assertEqual(list(root.glob("blocked-*")), [])
                with patch("conflux_routing.select",
                           side_effect=Reason("no_eligible_candidate")):
                    with self.assertRaises(Reason):
                        _select_once(s, q, {}, 0, root)
                s["nodes"]["a"]["acceptance"] = "passed"
                _select_once(s, q, {}, 0, root)


class TtlAlignmentTests(unittest.TestCase):
    def test_preflight_ttl_equals_default_300(self):
        self.assertEqual(PREFLIGHT_TTL, DEFAULT_TTL)
        self.assertEqual(DEFAULT_TTL, 300)


if __name__ == "__main__":
    unittest.main()
