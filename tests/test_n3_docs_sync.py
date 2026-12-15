"""N3 docs/skill sync guards plus explicit regressions for the rebalanced rules."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import conflux_routing
from conflux_adapter import check_channel, default_pool_allowed
from conflux_go import _pick_route
from conflux_materialize import DirectiveUnmatched, prefixed_task_title, resolve_directive_model
from conflux_policy import load_policy, requires_paid
from conflux_routing import (
    _fill_trusted_pools,
    _policy_pool_trust,
    _pool_billing_tier,
    default_candidates,
    failure_streak,
    select,
)
from conflux_state import Reason, _fix_hint, initial, reason
from conflux_token_gate import token_gate
from conflux_usage import utc

ROOT = Path(__file__).resolve().parents[1]
FUTURE = 4000000000
NO_SESSION = {"ORCA_AGENT_SESSION_ID": "", "CONFLUX_COORD_HANDLE": ""}
DOCS = (
    ROOT / "README.md",
    ROOT / "CHANGELOG.md",
    ROOT / "docs/cli-contract.md",
    ROOT / "docs/design.md",
    ROOT / "docs/adr/0002-thin-cli-billing-and-5h-quota.md",
    ROOT / "docs/adr/0005-v2-stateful-guardrails-and-routing-kernel.md",
    ROOT / ".agents/skills/autonomy/references/authoritative-rules.md",
    ROOT / ".agents/skills/dispatch/SKILL.md",
    ROOT / ".agents/skills/autonomy/SKILL.md",
    ROOT / ".agents/skills/autonomy/references/v2.md",
)


def _card(**kw):
    base = dict(goal="g", inputs="i", output="o", evidence="e", risk="low",
                permission="read", deps=[], role="make", domain="code", difficulty="M")
    return dict(base, **kw)


def _route(agent="codex", model="example", billing="subscription", **kw):
    return dict(agent=agent, profile="default", model=model, billing=billing,
                keep_open_default=False, **kw)


def _attempt(aid, result="failed", agent="dsh", **kw):
    a = dict(attempt=aid, action="make", target="t-" + aid, pool="dsh", reserve=1,
             start=0, epoch=1, result=result,
             plan=dict(requested=dict(agent=agent, profile="default", model="default")))
    return dict(a, **kw)


def _fake_orca(path, source):
    if os.name == "nt":
        script = path.with_suffix(".py")
        script.write_text(source, encoding="utf-8")
        wrapper = path.with_suffix(".cmd")
        wrapper.write_text(f'@echo off\n"{sys.executable}" "%~dp0{script.name}" %*\n',
                           encoding="utf-8")
        return wrapper
    path.write_text(f"#!{sys.executable}\n" + source, encoding="utf-8")
    path.chmod(0o700)
    return path


class DocSyncGuardTests(unittest.TestCase):
    def _texts(self):
        return {path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
                for path in DOCS}

    def test_no_stale_old_semantics_remain(self):
        stale = (
            "agy_non_cache_tokens < codex_non_cache_tokens",
            "仅低风险且 `poolQualified=true`",
            "DSH 低风险与非独审/非操作约束",
            "DSH 仅承接经适配器校验的低风险",
            "策略精确交集",
            "精确策略交集",
            "匹配静态策略",
            "未冻结 `--user-directive`/`--authorize-paid`",
            "付费路由另须 `--authorize-paid`",
            "付费路由的 `--authorize-paid`",
            "旧 `conflux dispatch`",
            "旧兼容入口",
        )
        for name, text in self._texts().items():
            for phrase in stale:
                with self.subTest(doc=name, phrase=phrase):
                    self.assertNotIn(phrase, text)

    def test_live_docs_carry_new_contract(self):
        t = self._texts()
        contract = t["docs/cli-contract.md"]
        for token in ("0.6 × codex_non_cache_tokens", "CONFLUX_AGY_CODEX_RATIO",
                      "`research`/`verify`/`make`/`design`", "风险 `low`/`medium`",
                      "directive_unmatched", "failureDowngrade", "连败降级",
                      "`[role] `", "内部/应急", "字面路由优先", "`resolvedModel`",
                      "混合 `billing`", "`--user-directive` 即免另传 `--authorize-paid`"):
            self.assertIn(token, contract, token)
        design = t["docs/design.md"]
        for token in ("0.6 × codex", "通配符", "内部/应急", "连败", "directive_unmatched",
                      "research`/`verify`/`make`/`design`"):
            self.assertIn(token, design, token)
        for name in ("docs/adr/0002-thin-cli-billing-and-5h-quota.md",
                     "docs/adr/0005-v2-stateful-guardrails-and-routing-kernel.md"):
            for token in ("0.6", "内部/应急", "通配符", "resolvedModel"):
                self.assertIn(token, t[name], (name, token))
        rules = t[".agents/skills/autonomy/references/authoritative-rules.md"]
        for token in ("0.6 × codex", "`research`/`verify`/`make`/`design`",
                      "directive_unmatched", "字面优先", "已豁免",
                      "--user-directive", "--authorize-paid"):
            self.assertIn(token, rules, token)
        dispatch = t[".agents/skills/dispatch/SKILL.md"]
        for token in ("内部/应急", "directive_unmatched", "DSH 放宽", "AGY 0.6", "连败换路"):
            self.assertIn(token, dispatch, token)
        readme = t["README.md"]
        for token in ("内部/应急", "CONFLUX_AGY_CODEX_RATIO", "0.6", "通配符",
                      "`--user-directive` 即免另传 `--authorize-paid`"):
            self.assertIn(token, readme, token)
        changelog = t["CHANGELOG.md"]
        for token in ("## v0.8.2", "0.6", "通配符", "内部/应急", "directive_unmatched"):
            self.assertIn(token, changelog, token)

    def test_hot_layer_byte_redlines(self):
        hot = sum(len((ROOT / name).read_bytes()) for name in (
            ".agents/skills/autonomy/SKILL.md",
            ".agents/skills/dispatch/SKILL.md",
            "AGENTS.md",
        ))
        self.assertLessEqual(hot, 6144)
        self.assertLessEqual(len((ROOT / ".agents/skills/autonomy/references/v2.md").read_bytes()), 3072)


class DshChannelRegressionTests(unittest.TestCase):
    POLICY = dict(agent="dsh", profile="default", model="default",
                  billing="low_cost", keep_open_default=False)

    def _check(self, role, risk, candidate=None, directive=None, permission="read"):
        card = _card(role=role, risk=risk, permission=permission)
        return check_channel(
            "dsh", "default", None, None, card,
            candidate if candidate is not None else {"poolQualified": True},
            self.POLICY, lambda: True, {}, user_directive=directive)

    def test_medium_make_allowed_medium_review_and_high_rejected(self):
        self.assertEqual(self._check("make", "medium", permission="write"), (True, None))
        for role, risk in (("review", "medium"), ("review", "low"),
                           ("make", "high"), ("operate", "low"), ("coordinate", "low")):
            with self.subTest(role=role, risk=risk):
                self.assertEqual(self._check(role, risk), (False, "dsh_role_or_risk"))

    def test_auto_enumeration_stays_low_risk_read_only(self):
        pools = {"dsh": dict(agent="dsh", available=True, cost=1, seconds=5,
                             poolQualified=True)}
        policy = {("dsh", "default", "default"): self.POLICY}
        for role in ("research", "verify"):
            card = _card(role=role, risk="low", permission="read")
            self.assertTrue(default_pool_allowed("dsh", card, pools["dsh"])[0])
            self.assertTrue(default_candidates(card, pools, policy))
        for role in ("make", "design"):
            card = _card(role=role, risk="low", permission="read")
            self.assertFalse(default_pool_allowed("dsh", card, pools["dsh"])[0])
            self.assertEqual(default_candidates(card, pools, policy), [])
        for card in (
            _card(role="research", risk="medium", permission="read"),
            _card(role="research", risk="low", permission="write"),
            _card(role="research", risk="low", permission="read", tools=["shell"]),
            _card(role="research", risk="low", permission="read", independent=True),
        ):
            with self.subTest(card=card):
                self.assertEqual(default_candidates(card, pools, policy), [])


class SelectRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        patcher = patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home), **NO_SESSION})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CONFLUX_ROUTING", None)
        self.policy = self.home / "policy.json"
        self.policy.write_text(json.dumps({"routes": [
            _route("dsh", "example", "low_cost"),
            _route("codex", "example", "subscription"),
        ]}), encoding="utf-8")
        self.spec = self.home / "spec.txt"
        self.spec.write_text("task", encoding="utf-8")

    def _select(self, card, attempts=(), directive=None):
        state = initial(dict(project="p", task="t", run="r", confirmed=True,
                             owner="one", contract="c", nodes={"a": card},
                             decisions=[], next="a", title="d",
                             budget={"dsh": 100, "codex": 100}, qualifications=[],
                             protocol="2.3"))
        state["nodes"]["a"]["attempts"] = list(attempts)
        cand = lambda agent, cost: dict(
            route=[agent, "default", "example"], pool=agent, channel=agent,
            allowed=True, available=True, local=True, poolQualified=(agent == "dsh"),
            ability=[card["role"], card["domain"], card["difficulty"]], tools=[],
            permissions=["read", "write"], risks=["low", "medium", "high"],
            cost=cost, seconds=5, quality=1)
        state["qualifications"] = [cand("dsh", 1), cand("codex", 2)]
        q = dict(node="a", action="make", target="out", spec=str(self.spec),
                 authorized=True,
                 pools={"dsh": dict(balance=100, closing=0, expires=FUTURE),
                        "codex": dict(balance=100, closing=0, expires=FUTURE)})
        if directive:
            q["userDirective"] = directive
        with patch.dict(os.environ, {"CONFLUX_POLICY": str(self.policy)}), \
                patch.object(conflux_routing, "verify_candidate_catalog",
                             return_value=(True, "example", None)):
            select(state, q, {"x": state})
        return q

    def test_dsh_medium_make_dispatches_via_select(self):
        q = self._select(_card(role="make", risk="medium", permission="write"))
        self.assertEqual(q["plan"]["route"]["agent"], "dsh")
        self.assertTrue(q["plan"]["title"].startswith("[make] "))

    def test_two_dsh_failures_switch_to_codex_one_keeps_dsh(self):
        q = self._select(_card(permission="write"),
                         attempts=[_attempt("a1"), _attempt("a2")])
        self.assertEqual(q["plan"]["route"]["agent"], "codex")
        self.assertIn("连败降级", q["plan"]["reason"])
        self.assertEqual(q["plan"]["selection"]["failureDowngrade"], ["dsh"])
        single = self._select(_card(permission="write"), attempts=[_attempt("a1")])
        self.assertEqual(single["plan"]["route"]["agent"], "dsh")
        node = {"attempts": [_attempt("a1"), _attempt("a2"), _attempt("b1", agent="codex")]}
        self.assertEqual(failure_streak(node, _card(), "dsh"), 2)

    def test_title_prefix_is_idempotent(self):
        self.assertEqual(prefixed_task_title("make", "制作-1"), "[make] 制作-1")
        self.assertEqual(prefixed_task_title("make", "[make] 制作-1"), "[make] 制作-1")
        self.assertEqual(prefixed_task_title("research", "[research] custom"),
                         "[research] custom")


class RatioGateRegressionTests(unittest.TestCase):
    NOW = "2026-11-26T10:00:00Z"

    def _gate(self, codex_tokens, agy_tokens, ratio=None):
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

    def test_default_and_explicit_point_six_strict_boundary(self):
        for ratio in (None, "0.6", "0.60"):
            with self.subTest(ratio=ratio):
                self.assertTrue(self._gate(100, 59, ratio))
                self.assertFalse(self._gate(100, 60, ratio))
                self.assertFalse(self._gate(100, 61, ratio))

    def test_invalid_ratio_values_fall_back_to_point_six(self):
        for ratio in ("bad", "nan", "inf", "-0.1"):
            with self.subTest(ratio=ratio):
                self.assertTrue(self._gate(100, 59, ratio))
                self.assertFalse(self._gate(100, 60, ratio))
        self.assertTrue(self._gate(100, 49, "0.5"))
        self.assertFalse(self._gate(100, 50, "0.5"))


class WildcardDirectiveRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.policy = self.home / "policy.json"
        self.cache = self.home / "catalog_cache.json"
        patcher = patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "CONFLUX_CATALOG_CACHE": str(self.cache), **NO_SESSION})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CONFLUX_ROUTING", None)

    def _cache(self, agent, models, cached_at=None):
        entry = dict(agent=agent, environment="local", status="ok",
                     cachedAt=int(time.time()) if cached_at is None else cached_at,
                     models=models)
        self.cache.write_text(json.dumps({"local:" + agent: entry}), encoding="utf-8")

    def _write(self, routes):
        self.policy.write_text(json.dumps({"routes": routes}), encoding="utf-8")

    def test_wildcard_literal_wins_and_double_field_paid_denied(self):
        self._cache("codex", [dict(id="gpt-a", resolvedModel="gpt-a"),
                              dict(id="gpt-b", resolvedModel="real-b")])
        self._write([_route("codex", "gpt-*", "low_cost"),
                     _route("codex", "gpt-a", "subscription")])
        routes, _ = load_policy(self.policy)
        self.assertEqual(set(routes), {("codex", "default", "gpt-a"),
                                       ("codex", "default", "gpt-b")})
        self.assertEqual(routes[("codex", "default", "gpt-a")]["billing"], "subscription")
        self.assertEqual(routes[("codex", "default", "gpt-b")]["model"], "gpt-b")
        self.assertTrue(requires_paid("codex", "alias", "claude-opus-4"))
        self.assertTrue(requires_paid("claude", "anything"))
        self.assertFalse(requires_paid("codex", "gpt-a", "gpt-a"))
        self._cache("codex", [dict(id="alias-1", resolvedModel="claude-opus-4")])
        self._write([_route("codex", "alias-*", "low_cost")])
        with self.assertRaises(ValueError):
            load_policy(self.policy)
        self._write([_route("codex", "gpt-*", "paid")])
        with self.assertRaises(ValueError):
            load_policy(self.policy)
        self._write([_route("co*", "m", "low_cost")])
        with self.assertRaises(ValueError):
            load_policy(self.policy)

    def test_mixed_pool_fail_closed_never_laundered(self):
        routes = {
            ("codex", "default", "a"): _route("codex", "a", "low_cost", pool="mix"),
            ("claude", "default", "a"): _route("claude", "a", "paid", pool="mix"),
        }
        cfg = {"mix": {"unmetered": True}}
        self.assertEqual(_policy_pool_trust("mix", {}, routes, cfg), (True, False))
        self.assertEqual(_pool_billing_tier("mix", routes, cfg), "paid")
        with self.assertRaises(Reason) as error:
            _fill_trusted_pools({"pools": {}}, {"protocol": "2.3", "budget": {"mix": 100}},
                                routes, cfg, None, missing_out={})
        self.assertEqual(reason(error.exception), "missing_measurement:mix.balance")

    def test_directive_unmatched_and_cached_model_pin(self):
        self._cache("codex", [dict(id="gpt-a", resolvedModel="gpt-a"),
                              dict(id="gpt-b", resolvedModel="gpt-b-real")])
        self._write([_route("dsh", "default", "low_cost"),
                     _route("codex", "gpt-*", "low_cost")])
        picked = _pick_route(self.policy, None, "research", "use gpt-b", "")
        self.assertEqual(picked[0], ("codex", "default", "gpt-b"))
        empty = self.home / "empty-bin"
        empty.mkdir()
        with patch.dict(os.environ, {"PATH": str(empty)}):
            with self.assertRaises(Reason) as error:
                _pick_route(self.policy, None, "research", "use gpt-ghost", "")
        self.assertEqual(reason(error.exception), "directive_unmatched")
        self.assertIn("fix=", _fix_hint("directive_unmatched"))
        routes, _ = load_policy(self.policy)
        with self.assertRaises(DirectiveUnmatched):
            resolve_directive_model("use gpt-ghost", routes, catalog={
                "local:codex": dict(agent="codex", environment="local", status="ok",
                                    cachedAt=int(time.time()),
                                    models=[dict(id="gpt-a", resolvedModel="gpt-a")]),
            }, allow_discover=False)


class PaidDirectiveExemptionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.work = self.home / "work"
        self.work.mkdir()
        self.policy = self.home / "policy.json"
        self.ledger = self.home / "ledger.jsonl"
        self.orca = _fake_orca(
            self.home / "orca",
            "import json\n"
            "print(json.dumps({'dispatchId':'d1','result':{'dispatchId':'d1'}}))\n")
        self.env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                        **NO_SESSION)
        self.env.pop("CONFLUX_CATALOG_CACHE", None)
        cache = self.home / ".local/state/conflux/v2/catalog_cache.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({
            "local:claude": dict(agent="claude", environment="local", status="ok",
                                 cachedAt=int(time.time()),
                                 models=[dict(id="example", resolvedModel="example",
                                              efforts=[], effortsKnown=True)])
        }), encoding="utf-8")
        self.policy.write_text(json.dumps({"routes": [
            _route("claude", "example", "paid")]}), encoding="utf-8")

    def _run(self, *options):
        return subprocess.run(
            [sys.executable, str(ROOT / "conflux.py"), "dispatch", "--policy",
             str(self.policy), "--agent", "claude", "--profile", "default",
             "--model", "example", "--cwd", str(self.work), "--orca-bin",
             str(self.orca), "--ledger", str(self.ledger), *options, "--", "--json"],
            capture_output=True, text=True, cwd=str(ROOT), env=self.env)

    def test_user_directive_exempts_authorize_paid_and_disabled_still_blocks(self):
        denied = self._run()
        self.assertEqual(denied.returncode, 2)
        self.assertIn("paid route requires --authorize-paid or --user-directive",
                      denied.stderr)
        ok = self._run("--user-directive", "user picked claude")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertTrue(self.ledger.is_file())
        prefs = self.home / ".config/conflux/preferences.json"
        prefs.parent.mkdir(parents=True)
        prefs.write_text(json.dumps({"version": 1, "rules": [
            {"agent": "claude", "model": "example", "tier": "disabled",
             "priority": 5, "requirePaid": False}]}), encoding="utf-8")
        blocked = self._run("--user-directive", "explicit")
        self.assertEqual(blocked.returncode, 2)


if __name__ == "__main__":
    unittest.main()
