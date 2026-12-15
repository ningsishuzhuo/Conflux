"""N2 regressions: go directive honoring, tiered pool measurement fallback,
stale-run handling, and named require codes with fix hints."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import conflux_routing
from conflux_events import event, view
from conflux_go import _directive_score, _directive_tokens, _frozen_warning_label, _pick_route
from conflux_quick import _policy_gate
from conflux_routing import _fill_trusted_pools, amount, select
from conflux_state import Reason, _fix_hint, _is_stale_run, initial, mutate, reason, save

ROOT = Path(__file__).resolve().parents[1]
FUTURE = 4000000000
_NO_SESSION = {"ORCA_AGENT_SESSION_ID": "", "CONFLUX_COORD_HANDLE": ""}


def _card(**kw):
    base = dict(goal="g", inputs="i", output="o", evidence="e", risk="low",
                permission="read", deps=[], role="make", domain="code", difficulty="M")
    return dict(base, **kw)


def _route(agent="codex", billing="subscription", model="example", **kw):
    return dict(agent=agent, profile="default", model=model, billing=billing,
                keep_open_default=False, **kw)


def _routes(*routes):
    return {(r["agent"], r["profile"], r["model"]): r for r in routes}


class GoDirectiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        patcher = patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home), **_NO_SESSION})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CONFLUX_CATALOG_CACHE", None)
        cache = self.home / ".local/state/conflux/v2/catalog_cache.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        cache.write_text(json.dumps({
            f"local:{agent}": dict(agent=agent, environment="local", status="ok", cachedAt=now,
                                   models=[dict(id=model, resolvedModel=model,
                                                efforts=[], effortsKnown=True)
                                           for model in ("example", "opus-pro")])
            for agent in ("codex", "dsh", "claude", "antigravity")
        }), encoding="utf-8")

    def _policy(self, root, routes):
        path = root / "policy.json"
        path.write_text(json.dumps({"routes": routes}), encoding="utf-8")
        return path

    def _both(self, root):
        return self._policy(root, [
            _route("dsh", "low_cost"), _route("claude", "paid")])

    def test_named_directive_outranks_low_cost_dsh(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._both(Path(tmp))
            picked = _pick_route(path, None, "research", "claude", "test")
            self.assertIsNotNone(picked)
            self.assertEqual(picked[1]["agent"], "claude")

    def test_unnamed_directive_keeps_low_cost_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._both(Path(tmp))
            picked = _pick_route(path, None, "research", "user asked", "approved")
            self.assertIsNotNone(picked)
            self.assertEqual(picked[1]["agent"], "dsh")

    def test_model_word_directive_selects_named_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._policy(Path(tmp), [
                _route("dsh", "low_cost"), _route("claude", "paid", model="opus-pro")])
            picked = _pick_route(path, None, "research", "use opus", "test")
            self.assertIsNotNone(picked)
            self.assertEqual(picked[1]["model"], "opus-pro")

    def test_disabled_cannot_be_bypassed_by_named_directive(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._both(Path(tmp))
            prefs = dict(version=1, rules=[dict(agent="claude", tier="disabled",
                                                 priority=5, requirePaid=False)])
            picked = _pick_route(path, prefs, "research", "claude", "test")
            self.assertIsNotNone(picked)
            self.assertEqual(picked[1]["agent"], "dsh")

    def test_directive_score_exact_agent_and_model(self):
        tokens = _directive_tokens("please use Claude")
        self.assertEqual(_directive_score(tokens, "claude", "default", "example"), 80)
        self.assertEqual(_directive_score(tokens, "dsh", "default", "example"), 0)

    def test_go_cli_dry_run_selects_claude_with_directive(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            work = home / "work"
            work.mkdir(parents=True)
            cache = home / ".local/state/conflux/v2/catalog_cache.json"
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps({
                f"local:{agent}": dict(agent=agent, environment="local", status="ok",
                                       cachedAt=int(time.time()),
                                       models=[dict(id="example", resolvedModel="example",
                                                    efforts=[], effortsKnown=True)])
                for agent in ("codex", "dsh", "claude", "antigravity")
            }), encoding="utf-8")
            env = dict(os.environ, HOME=str(home), USERPROFILE=str(home),
                       CONFLUX_POLICY=str(ROOT / "policy.json"),
                       CONFLUX_LEDGER=str(home / "ledger.jsonl"))
            for name in ("CONFLUX_ROUTING", "ORCA_AGENT_SESSION_ID", "CONFLUX_COORD_HANDLE"):
                env.pop(name, None)
            proc = subprocess.run(
                [sys.executable, str(ROOT / "conflux.py"), "go", "--role", "verify",
                 "--spec-stdin", "--cwd", str(work), "--user-directive", "claude",
                 "--authorize-paid", "test", "--dry-run"],
                input="spec body", text=True, capture_output=True, env=env, cwd=str(ROOT))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["agent"], "claude")


class TieredMeasurementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.meas = self.home / "pool_measurements.json"
        patcher = patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "CONFLUX_POOL_MEASUREMENTS": str(self.meas), **_NO_SESSION})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CONFLUX_ROUTING", None)

    def test_low_cost_pool_unmetered_despite_placeholder_false(self):
        routes = _routes(_route("dsh", "low_cost", pool="dsh"),
                         _route("codex", "subscription", pool="codex"))
        q = {"pools": {"dsh": {"unmetered": False}, "codex": {"balance": 1}}}
        missing = {}
        _fill_trusted_pools(q, dict(protocol="2.3", budget={"dsh": 100, "codex": 100}),
                            routes, {}, None, missing_out=missing)
        self.assertIs(q["pools"]["dsh"]["unmetered"], True)
        self.assertEqual(missing.get("codex"), "missing_measurement:codex.closing")

    def test_paid_pool_missing_measurement_hard_fails_without_directive(self):
        routes = _routes(_route("dsh", "low_cost", pool="dsh"),
                         _route("claude", "paid", pool="claude"))
        q = {"pools": {}}
        state = dict(protocol="2.3", budget={"dsh": 100, "claude": 100})
        with self.assertRaises(Reason) as error:
            _fill_trusted_pools(q, state, routes, {}, None, missing_out={})
        self.assertEqual(reason(error.exception), "missing_measurement:claude.balance")
        # With explicit user authorization the paid pool defers like others
        # (selection still requires its grant/measurement to dispatch).
        q2 = {"pools": {}}
        missing = {}
        _fill_trusted_pools(q2, state, routes, {}, "claude", missing_out=missing)
        self.assertEqual(missing.get("claude"), "missing_measurement:claude.balance")

    def test_select_falls_back_to_unmetered_pool(self):
        policy = self.home / "policy.json"
        policy.write_text(json.dumps({"routes": [
            _route("dsh", "low_cost", pool="dsh"),
            _route("codex", "subscription", pool="codex"),
        ]}), encoding="utf-8")
        spec = self.home / "spec.txt"
        spec.write_text("task", encoding="utf-8")
        s = initial(dict(project="p", task="t", run="r", confirmed=True, owner="coord",
                         nodes={"a": _card()}, decisions=[], next="make", title="t",
                         contract="c", budget={"dsh": 100, "codex": 100},
                         qualifications=[]))
        cand = lambda agent: dict(route=[agent, "default", "example"], pool=agent,
                                  channel="one", allowed=True, available=True, local=True,
                                  tools=[], ability=["make", "code", "M"],
                                  permissions=["read", "write"], risks=["low"],
                                  cost=1, seconds=5, quality=1)
        s["qualifications"] = [cand("codex"), cand("dsh")]
        q = dict(node="a", action="make", target="out", spec=str(spec), authorized=True,
                 pools={"codex": {"balance": 1}, "dsh": {"unmetered": False}})
        with patch.dict(os.environ, {"CONFLUX_POLICY": str(policy)}), \
                patch.object(conflux_routing, "check_channel", return_value=(True, None)), \
                patch.object(conflux_routing, "verify_candidate_catalog",
                             return_value=(True, "example", None)):
            select(s, q, {"x": s})
        self.assertEqual(q["plan"]["route"]["agent"], "dsh")

    def test_quick_gate_excludes_unmeasured_subscription_pool(self):
        policy = self.home / "policy.json"
        policy.write_text(json.dumps({"routes": [
            _route("dsh", "low_cost", pool="dsh"),
            _route("codex", "subscription", pool="codex"),
            _route("claude", "paid", pool="claude"),
        ]}), encoding="utf-8")
        with patch.dict(os.environ, {"CONFLUX_POLICY": str(policy)}):
            pools, quals = _policy_gate()
        self.assertIn("dsh", pools)
        self.assertNotIn("codex", pools)
        self.assertNotIn("claude", pools)
        self.assertNotIn("claude", pools)
        agents = {c["route"][0] for c in quals}
        self.assertNotIn("claude", agents)
        self.meas.write_text(json.dumps(
            {"codex": dict(balance=10, closing=0, expires=FUTURE)}), encoding="utf-8")
        with patch.dict(os.environ, {"CONFLUX_POLICY": str(policy)}):
            pools, _quals = _policy_gate()
        self.assertIn("codex", pools)


class StaleRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        patcher = patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "CONFLUX_STALE_RUN_SECONDS": "3600", **_NO_SESSION})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CONFLUX_ROUTING", None)

    def _state(self, bound="sessA", aged=True, attempt_result="unknown"):
        s = initial(dict(project="p", task="t", run="r", confirmed=True,
                         owner="session:sessA", nodes={"a": _card()}, decisions=[],
                         next="make", title="t", contract="c",
                         budget={"p": 20}, qualifications=[]))
        s["ownerSession"] = bound
        old = int(time.time()) - 7200
        if aged:
            s["start"] = old
            s["updated"] = old
        s["nodes"]["a"]["attempts"] = [dict(attempt="a1", result=attempt_result,
                                            action="make", target="out", pool="p",
                                            reserve=1, start=old if aged else int(time.time()),
                                            epoch=1)]
        return s

    def test_is_stale_run_aged_no_active_worker(self):
        s = self._state()
        self.assertTrue(_is_stale_run(s))
        fresh = self._state(aged=False)
        self.assertFalse(_is_stale_run(fresh))
        closed = self._state()
        closed["status"] = "closed"
        closed["closed"] = True
        self.assertFalse(_is_stale_run(closed))

    def test_stale_run_closes_cleanly_from_successor_session(self):
        s = self._state()
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessB",
                                      "CONFLUX_COORD_HANDLE": ""}):
            mutate("close", s, {"owner": "session:sessA"}, {"x": s})
        self.assertTrue(s["closed"])
        self.assertTrue(s["staleClosed"])

    def test_fresh_inflight_close_from_other_session_rejected(self):
        s = self._state(aged=False)
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessB",
                                      "CONFLUX_COORD_HANDLE": ""}):
            with self.assertRaises(Reason):
                mutate("close", s, {"owner": "session:sessA"}, {"x": s})

    def test_view_surfaces_stale_warning(self):
        old = int(time.time()) - 7200
        s = dict(version=1, epoch=1, updated=old, start=old - 10, next="make",
                 blocker="", hash="h",
                 nodes={"a": dict(card=_card(), acceptance="pending",
                                  attempts=[dict(attempt="a1", result="unknown",
                                                 action="make", target="out", pool="p",
                                                 reserve=1, start=old, epoch=1)],
                                  feedback=[])})
        data = view("status", s, {}, {})
        self.assertTrue(data["stale"])
        self.assertEqual(data["warnings"], ["stale_frozen_run"])

    def test_go_warning_label_stale_vs_active(self):
        root = self.home / ".local/state/conflux/v2"
        root.mkdir(parents=True)
        work = self.home / "work"
        work.mkdir(parents=True)
        old = int(time.time()) - 7200

        def run_dict(updated):
            return dict(run="r", scope=["u", "h", "p", "t"], start=updated,
                        updated=updated, workspace={"path": str(work)},
                        nodes={"a": dict(card=_card(), acceptance="pending",
                                         attempts=[dict(result="unknown", start=updated)],
                                         feedback=[])})

        save(root, root / "runs.json", {"k": run_dict(old)})
        self.assertEqual(_frozen_warning_label(work), "stale_frozen_run")
        save(root, root / "runs.json", {"k": run_dict(int(time.time()))})
        self.assertEqual(_frozen_warning_label(work), "active_frozen_run")


class NamedRequireTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        patcher = patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home), **_NO_SESSION})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CONFLUX_ROUTING", None)

    def _state(self, attempts=None, **card_kw):
        s = initial(dict(project="p", task="t", run="r", confirmed=True, owner="one",
                         contract="c", nodes={"a": _card(**card_kw)}, decisions=[],
                         next="x", title="d", budget={"p": 20}, qualifications=[]))
        if attempts is not None:
            s["nodes"]["a"]["attempts"] = attempts
        return s

    def _attempt(self, aid="a1", result="unknown", **kw):
        return dict(dict(attempt=aid, result=result, action="make", target="out",
                         pool="p", reserve=1, start=0, epoch=1), **kw)

    def _intent_q(self, **kw):
        return dict(dict(node="a", action="make", attempt="a2", target="out",
                         pool="p", reserve=1, authorized=True,
                         balance=10, closing=0, expires=FUTURE), **kw)

    def test_target_conflict_named(self):
        s = self._state([self._attempt()])
        with self.assertRaises(Reason) as error:
            event("intent", s, self._intent_q(action="review"), {"x": s})
        self.assertEqual(reason(error.exception), "target_conflict")

    def test_duplicate_attempt_named(self):
        s = self._state([self._attempt(result="done", target="t1")])
        with self.assertRaises(Reason) as error:
            event("intent", s, self._intent_q(attempt="a1", target="other"), {"x": s})
        self.assertEqual(reason(error.exception), "duplicate_attempt")

    def test_takeover_required_named(self):
        s = self._state([self._attempt(result="absent")])
        with self.assertRaises(Reason) as error:
            event("intent", s, self._intent_q(), {"x": s})
        self.assertEqual(reason(error.exception), "takeover_required")

    def test_route_mismatch_named(self):
        s = self._state([], route=["codex", "default", "example"], userDirective="codex")
        q = self._intent_q(plan={"route": dict(agent="claude", profile="default",
                                                model="example")})
        with self.assertRaises(Reason) as error:
            event("intent", s, q, {"x": s})
        self.assertEqual(reason(error.exception), "route_mismatch")

    def test_fix_hints_present_for_new_codes(self):
        for code in ("target_conflict", "duplicate_attempt", "takeover_required",
                     "route_mismatch", "currency_mismatch", "insufficient_pool_free",
                     "budget_exceeded", "invalid_field:reserve",
                     "missing_measurement:p.balance"):
            hint = _fix_hint(code)
            self.assertIsNotNone(hint, code)
            self.assertIn("fix=", hint)

    def test_amount_named_code(self):
        with self.assertRaises(Reason) as error:
            amount("x")
        self.assertEqual(reason(error.exception), "invalid_field:amount")


if __name__ == "__main__":
    unittest.main()
