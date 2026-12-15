"""N5 rework regressions: mixed-pool fail-closed, catalog fail-closed,
resolvedModel disabled blocking, claude subscription consistency, failed
progress rendering and directive token parsing."""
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
from conflux_events import _FAILURE_STATES, _sanitize_evidence, parse_worker_show, view
from conflux_go import _pick_route
from conflux_materialize import DirectiveUnmatched, resolve_directive_model, route_requires_paid
from conflux_quick import _policy_gate
from conflux_routing import _fill_trusted_pools, _policy_pool_trust, _pool_billing_tier, select
from conflux_state import Reason, _V2_SCHEMAS, initial, reason

ROOT = Path(__file__).resolve().parents[1]
FUTURE = 4000000000
NO_SESSION = {"ORCA_AGENT_SESSION_ID": "", "CONFLUX_COORD_HANDLE": ""}


def _card(**kw):
    base = dict(goal="g", inputs="i", output="o", evidence="e", risk="low",
                permission="read", deps=[], role="make", domain="code", difficulty="M")
    return dict(base, **kw)


def _route(agent="codex", model="example", billing="subscription", **kw):
    return dict(agent=agent, profile=kw.pop("profile", "default"), model=model,
                billing=billing, keep_open_default=False, **kw)


def _cache(path, entries):
    now = int(time.time())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        f"local:{agent}": dict(agent=agent, environment="local", status="ok",
                               cachedAt=now, models=models)
        for agent, models in entries.items()
    }), encoding="utf-8")


def _fake_orca(path, source):
    if os.name == "nt":
        script = path.with_suffix(".py")
        script.write_text(source, encoding="utf-8")
        wrapper = path.with_suffix(".cmd")
        wrapper.write_text(f'@echo off\n"{sys.executable}" "%~dpn0.py" %*\n',
                           encoding="utf-8")
        return wrapper
    path.write_text(f"#!{sys.executable}\n" + source, encoding="utf-8")
    path.chmod(0o700)
    return path


class N5FailureAndProgressTests(unittest.TestCase):
    def test_progress_renders_failed_attempt_without_keyerror(self):
        s = initial(dict(project="p", task="t", run="r", confirmed=True, owner="one",
                         contract="c", nodes={"a": _card()}, decisions=[],
                         next="a", title="d", budget={"p": 100}, qualifications=[]))
        s.update(updated=s["start"], hash="h")
        s["nodes"]["a"]["attempts"] = [dict(
            attempt="a1", action="make", target="out", pool="p", reserve=1,
            start=0, end=1, epoch=1, result="failed", executor="dsh",
            plan=dict(requested=dict(agent="dsh", profile="default", model="example"),
                      route=dict(agent="dsh", profile="default", model="example"),
                      reason="failed run", currency="USD"))]
        table = view("progress", s, {}, {})
        self.assertIn("失败", table)
        self.assertIn("failed", _V2_SCHEMAS["receipt"]["description"])

    def test_failure_states_unknown_terminal_and_evidence_text(self):
        for state in ("crashed", "lost", "timeout", "timed_out"):
            with self.subTest(state=state):
                self.assertIn(state, _FAILURE_STATES)
                parsed = parse_worker_show({
                    "ok": True, "result": {"dispatchId": "ctx-1", "state": state}},
                    "ctx-1")
                self.assertTrue(parsed["failed"])
                self.assertFalse(parsed["succeeded"])
                self.assertIn("failed", parsed["evidence"])
                self.assertNotIn("succeeded", parsed["evidence"])
        evidence = _sanitize_evidence(None, "ctx-1", "failed")
        self.assertNotIn("succeeded", evidence)
        self.assertIn("failed", evidence)


class N5MixedPoolAndQuickTests(unittest.TestCase):
    def test_unfrozen_mixed_pool_low_cost_route_requires_auth(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            work = home / "work"
            work.mkdir()
            policy = home / "policy.json"
            policy.write_text(json.dumps({
                "routes": [
                    _route("dsh", "example", "low_cost", pool="mix"),
                    _route("claude", "example", "paid", pool="mix"),
                ],
                "pools": {"mix": {"billing": "low_cost"}},
            }), encoding="utf-8")
            cache = home / ".local/state/conflux/v2/catalog_cache.json"
            _cache(cache, {
                "dsh": [dict(id="example", resolvedModel="example")],
                "claude": [dict(id="example", resolvedModel="example")],
            })
            marker = home / "called"
            orca = _fake_orca(home / "orca",
                              f"open({str(marker)!r}, 'w').write('called')\n")
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith("CONFLUX_") and k not in (
                       "ORCA_AGENT_SESSION_ID", "CONFLUX_COORD_HANDLE")}
            env.update(HOME=str(home), USERPROFILE=str(home))
            base = [sys.executable, str(ROOT / "conflux.py"), "dispatch",
                    "--policy", str(policy), "--agent", "dsh", "--profile", "default",
                    "--model", "example", "--cwd", str(work), "--orca-bin", str(orca)]
            denied = subprocess.run([*base, "--", "--json"], capture_output=True,
                                    text=True, cwd=str(ROOT), env=env)
            self.assertEqual(denied.returncode, 2, denied.stderr)
            self.assertIn("paid route requires --authorize-paid", denied.stderr)
            self.assertFalse(marker.exists())
            allowed = subprocess.run([*base, "--user-directive", "user picked dsh",
                                      "--", "--json"], capture_output=True,
                                     text=True, cwd=str(ROOT), env=env)
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            self.assertTrue(marker.exists())

    def test_complete_snapshot_mixed_pool_fails_closed_without_auth(self):
        routes = {
            ("codex", "default", "example"): _route("codex", "example", "low_cost", pool="mix"),
            ("claude", "default", "example"): _route("claude", "example", "paid", pool="mix"),
            ("dsh", "default", "example"): _route("dsh", "example", "low_cost", pool="mixb"),
            ("codex", "default", "other"): _route("codex", "other", "subscription", pool="mixb"),
        }
        self.assertEqual(_pool_billing_tier("mix", routes, {}), "paid")
        self.assertEqual(_pool_billing_tier("mixb", routes, {}), "mixed")
        self.assertEqual(_policy_pool_trust("mix", {}, routes, {}), (True, False))
        self.assertEqual(_policy_pool_trust("mixb", {}, routes, {}), (True, False))
        q = {"pools": {"mix": dict(balance=10, closing=0, expires=FUTURE)}}
        state = {"protocol": "2.3", "budget": {"mix": 100}}
        with self.assertRaises(Reason) as error:
            _fill_trusted_pools(q, state, routes, {}, None, missing_out={})
        self.assertTrue(reason(error.exception).startswith("missing_paid_authorization:mix"))
        allowed = {"pools": {"mix": dict(balance=10, closing=0, expires=FUTURE)}}
        _fill_trusted_pools(allowed, state, routes, {}, "user picked mix", missing_out={})
        self.assertEqual(allowed["pools"]["mix"]["balance"], 10)

    def test_quick_gate_excludes_mixed_pool_even_with_full_measurement(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            policy = home / "policy.json"
            policy.write_text(json.dumps({"routes": [
                _route("dsh", "example", "low_cost", pool="mix"),
                _route("codex", "example", "subscription", pool="mix"),
            ]}), encoding="utf-8")
            meas = home / "pool_measurements.json"
            meas.write_text(json.dumps({"mix": dict(balance=10, closing=0, expires=FUTURE)}),
                            encoding="utf-8")
            with patch.dict(os.environ, {
                "HOME": str(home), "USERPROFILE": str(home),
                "CONFLUX_POLICY": str(policy), "CONFLUX_POOL_MEASUREMENTS": str(meas),
                **NO_SESSION}):
                pools, _ = _policy_gate()
            self.assertNotIn("mix", pools)


class N5CatalogFailClosedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.policy = self.home / "policy.json"
        self.policy.write_text(json.dumps({"routes": [
            _route("codex", "example", "subscription")]}), encoding="utf-8")
        cache = self.home / ".local/state/conflux/v2/catalog_cache.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({
            "local:codex": dict(agent="codex", environment="local", status="ok",
                                cachedAt=int(time.time()) - 99999,
                                models=[dict(id="example", resolvedModel="example")])
        }), encoding="utf-8")
        self.empty = self.home / "empty-bin"
        self.empty.mkdir()
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith("CONFLUX_") and k not in (
                        "ORCA_AGENT_SESSION_ID", "CONFLUX_COORD_HANDLE")}
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home),
                        PATH=str(self.empty))

    def test_dispatch_stale_catalog_fails_closed(self):
        args = [sys.executable, str(ROOT / "conflux.py"), "dispatch",
                "--policy", str(self.policy), "--agent", "codex",
                "--profile", "default", "--model", "example",
                "--cwd", str(self.home), "--orca-bin", str(self.home / "no-orca")]
        denied = subprocess.run([*args, "--", "--json"], capture_output=True, text=True,
                                cwd=str(ROOT), env=self.env)
        self.assertEqual(denied.returncode, 2, denied.stderr)
        gated = subprocess.run([*args, "--user-directive", "explicit", "--", "--json"],
                               capture_output=True, text=True, cwd=str(ROOT), env=self.env)
        self.assertEqual(gated.returncode, 2, gated.stderr)
        self.assertIn("catalog_unavailable", gated.stderr)

    def test_go_stale_catalog_fails_closed_in_production_branch(self):
        with patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "PATH": str(self.empty), **NO_SESSION}):
            os.environ.pop("CONFLUX_CATALOG_CACHE", None)
            os.environ.pop("CONFLUX_ORCA_BIN", None)
            os.environ.pop("CONFLUX_ROUTING", None)
            self.assertIsNone(_pick_route(self.policy, None, "research", "", ""))

    def test_cache_missing_entry_returns_false_from_validate(self):
        from conflux_materialize import validate_route_catalog
        ok, resolved, why = validate_route_catalog(
            "codex", "example", catalog={}, discover_stale=False)
        self.assertFalse(ok)
        self.assertIsNone(resolved)
        self.assertEqual(why, "catalog_unavailable")
        self.assertTrue(route_requires_paid("codex", "example", "subscription"))


class N5UnfrozenDisabledTests(unittest.TestCase):
    def test_scoped_disabled_by_resolved_model_blocks_unfrozen_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            work = home / "work"
            work.mkdir()
            policy = home / "policy.json"
            policy.write_text(json.dumps({"routes": [
                _route("codex", "alias-1", "subscription")]}), encoding="utf-8")
            cache = home / ".local/state/conflux/v2/catalog_cache.json"
            _cache(cache, {"codex": [dict(id="alias-1", resolvedModel="gpt-real")]})
            prefs = home / ".config/conflux/preferences.json"
            prefs.parent.mkdir(parents=True)
            prefs.write_text(json.dumps({"version": 1, "rules": [
                dict(agent="codex", model="gpt-real", tier="disabled",
                     roles=["make"], domains=["code"], priority=10,
                     requirePaid=False)]}), encoding="utf-8")
            marker = home / "called"
            orca = _fake_orca(home / "orca",
                              f"open({str(marker)!r}, 'w').write('called')\n")
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith("CONFLUX_") and k not in (
                       "ORCA_AGENT_SESSION_ID", "CONFLUX_COORD_HANDLE")}
            env.update(HOME=str(home), USERPROFILE=str(home))
            base = [sys.executable, str(ROOT / "conflux.py"), "dispatch",
                    "--policy", str(policy), "--agent", "codex", "--profile", "default",
                    "--model", "alias-1", "--cwd", str(work), "--orca-bin", str(orca)]
            for option in ((), ("--user-directive", "use alias-1"),
                           ("--authorize-paid", "user approved paid")):
                with self.subTest(option=option):
                    result = subprocess.run([*base, *option, "--", "--json"],
                                            capture_output=True, text=True,
                                            cwd=str(ROOT), env=env)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("route blocked by local preferences", result.stderr)
                    self.assertFalse(marker.exists())

    def test_disabled_by_resolved_model_blocks_unfrozen_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            work = home / "work"
            work.mkdir()
            policy = home / "policy.json"
            policy.write_text(json.dumps({"routes": [
                _route("codex", "alias-1", "subscription")]}), encoding="utf-8")
            cache = home / ".local/state/conflux/v2/catalog_cache.json"
            _cache(cache, {"codex": [dict(id="alias-1", resolvedModel="claude-opus-4")]})
            prefs = home / ".config/conflux/preferences.json"
            prefs.parent.mkdir(parents=True)
            prefs.write_text(json.dumps({"version": 1, "rules": [
                dict(agent="codex", model="claude-opus-4", tier="disabled",
                     priority=10, requirePaid=False)]}), encoding="utf-8")
            marker = home / "called"
            orca = _fake_orca(home / "orca",
                              f"open({str(marker)!r}, 'w').write('called')\n")
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith("CONFLUX_") and k not in (
                       "ORCA_AGENT_SESSION_ID", "CONFLUX_COORD_HANDLE")}
            env.update(HOME=str(home), USERPROFILE=str(home))
            base = [sys.executable, str(ROOT / "conflux.py"), "dispatch",
                    "--policy", str(policy), "--agent", "codex", "--profile", "default",
                    "--model", "alias-1", "--cwd", str(work), "--orca-bin", str(orca)]
            for option in (("--user-directive", "use alias-1"),
                           ("--authorize-paid", "user approved paid")):
                with self.subTest(option=option):
                    result = subprocess.run([*base, *option, "--", "--json"],
                                            capture_output=True, text=True,
                                            cwd=str(ROOT), env=env)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("route blocked by local preferences", result.stderr)
                    self.assertFalse(marker.exists())


class N5UnfrozenScopedPreferenceTests(unittest.TestCase):
    def _dispatch(self, rule, billing="subscription", extra=()):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        work = home / "work"
        work.mkdir()
        policy = home / "policy.json"
        policy.write_text(json.dumps({"routes": [
            _route("codex", "example", billing)]}), encoding="utf-8")
        cache = home / ".local/state/conflux/v2/catalog_cache.json"
        _cache(cache, {"codex": [dict(id="example", resolvedModel="example")]})
        prefs = home / ".config/conflux/preferences.json"
        prefs.parent.mkdir(parents=True)
        prefs.write_text(json.dumps({"version": 1, "rules": [rule]}), encoding="utf-8")
        marker = home / "called"
        orca = _fake_orca(home / "orca",
                          f"open({str(marker)!r}, 'w').write('called')\n")
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("CONFLUX_") and k not in (
                   "ORCA_AGENT_SESSION_ID", "CONFLUX_COORD_HANDLE")}
        env.update(HOME=str(home), USERPROFILE=str(home))
        args = [sys.executable, str(ROOT / "conflux.py"), "dispatch",
                "--policy", str(policy), "--agent", "codex", "--profile", "default",
                "--model", "example", "--cwd", str(work), "--orca-bin", str(orca),
                *extra, "--", "--json"]
        return subprocess.run(args, capture_output=True, text=True,
                              cwd=str(ROOT), env=env), marker

    def _rule(self, **kw):
        base = dict(agent="codex", model="example", tier="restricted",
                    roles=["make"], domains=["code"], priority=10, requirePaid=False)
        return dict(base, **kw)

    def test_scoped_restricted_blocks_unfrozen_dispatch_unless_directed(self):
        rule = self._rule()
        denied, marker = self._dispatch(rule)
        self.assertEqual(denied.returncode, 2, denied.stderr)
        self.assertIn("route blocked by local preferences", denied.stderr)
        self.assertFalse(marker.exists())
        allowed, marker = self._dispatch(rule, extra=("--user-directive", "explicit"))
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertTrue(marker.exists())

    def test_scoped_avoid_blocks_unfrozen_dispatch_unless_directed(self):
        rule = self._rule(tier="avoid")
        denied, marker = self._dispatch(rule)
        self.assertEqual(denied.returncode, 2, denied.stderr)
        self.assertIn("route blocked by local preferences", denied.stderr)
        self.assertFalse(marker.exists())
        allowed, marker = self._dispatch(rule, extra=("--user-directive", "explicit"))
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertTrue(marker.exists())

    def test_scoped_require_paid_blocks_nonpaid_route_even_with_directive(self):
        rule = self._rule(tier="normal", requirePaid=True)
        for extra in ((), ("--user-directive", "explicit")):
            with self.subTest(extra=extra):
                denied, marker = self._dispatch(rule, extra=extra)
                self.assertEqual(denied.returncode, 2, denied.stderr)
                self.assertIn("route requires paid policy", denied.stderr)
                self.assertFalse(marker.exists())
        allowed, marker = self._dispatch(
            rule, billing="paid", extra=("--user-directive", "explicit"))
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertTrue(marker.exists())


class N5DirectiveAndClaudeBillingTests(unittest.TestCase):
    def test_ordinary_hyphen_digit_tokens_are_not_directive_unmatched(self):
        routes = {
            ("codex", "default", "gpt-a"): _route("codex", "gpt-a", "low_cost"),
            ("codex", "default", "gpt-b"): _route("codex", "gpt-b", "low_cost"),
        }
        cache = {"local:codex": dict(
            agent="codex", environment="local", status="ok", cachedAt=int(time.time()),
            models=[dict(id="gpt-a", resolvedModel="gpt-a"),
                    dict(id="gpt-b", resolvedModel="gpt-b")])}
        for directive in ("fix bug-123", "release 2026-12-16", "整理 N2-素材",
                          "independent=true"):
            with self.subTest(directive=directive):
                self.assertIsNone(resolve_directive_model(
                    directive, routes, catalog=cache, allow_discover=False))
        with self.assertRaises(DirectiveUnmatched):
            resolve_directive_model("use gpt-ghost", routes, catalog=cache,
                                    allow_discover=False)

    def test_go_authorize_paid_reason_is_not_parsed_as_model_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            policy = home / "policy.json"
            policy.write_text(json.dumps({"routes": [
                _route("dsh", "example", "low_cost"),
                _route("claude", "example", "paid"),
            ]}), encoding="utf-8")
            cache = home / ".local/state/conflux/v2/catalog_cache.json"
            _cache(cache, {
                "dsh": [dict(id="example", resolvedModel="example")],
                "claude": [dict(id="example", resolvedModel="example")],
            })
            with patch.dict(os.environ, {
                "HOME": str(home), "USERPROFILE": str(home), **NO_SESSION}):
                os.environ.pop("CONFLUX_CATALOG_CACHE", None)
                picked = _pick_route(policy, None, "research", "", "fix bug-123")
            self.assertIsNotNone(picked)
            self.assertEqual(picked[0][0], "dsh")

    def test_claude_subscription_matches_select_and_route_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            cache = home / ".local/state/conflux/v2/catalog_cache.json"
            _cache(cache, {
                "claude": [dict(id="example", resolvedModel="example")],
                "codex": [dict(id="alias-1", resolvedModel="claude-opus-4")],
            })
            spec = home / "spec.txt"
            spec.write_text("task", encoding="utf-8")
            policy = home / "policy.json"
            policy.write_text(json.dumps({"routes": [
                _route("claude", "example", "subscription"),
                _route("codex", "alias-1", "subscription"),
            ]}), encoding="utf-8")
            with patch.dict(os.environ, {
                "HOME": str(home), "USERPROFILE": str(home), **NO_SESSION}):
                os.environ.pop("CONFLUX_CATALOG_CACHE", None)
                self.assertFalse(route_requires_paid("claude", "example", "subscription"))
                self.assertTrue(route_requires_paid("codex", "alias-1", "subscription"))
                os.environ["CONFLUX_POLICY"] = str(policy)
                state = initial(dict(project="p", task="t", run="r", confirmed=True,
                                     owner="one", contract="c", nodes={"a": _card()},
                                     decisions=[], next="a", title="d",
                                     budget={"claude": 100, "codex": 100},
                                     qualifications=[]))
                claude_cand = dict(
                    route=["claude", "default", "example"], pool="claude",
                    channel="ch", allowed=True, available=True, local=True,
                    tools=[], ability=["make", "code", "M"],
                    permissions=["read", "write"], risks=["low"],
                    cost=1, seconds=5, quality=1)
                codex_cand = dict(
                    route=["codex", "default", "alias-1"], pool="codex",
                    channel="ch2", allowed=True, available=True, local=True,
                    tools=[], ability=["make", "code", "M"],
                    permissions=["read", "write"], risks=["low"],
                    cost=1, seconds=5, quality=1)
                state["qualifications"] = [claude_cand]
                q = dict(node="a", action="make", target="out", spec=str(spec),
                         authorized=True,
                         pools={"claude": dict(balance=10, closing=0, expires=FUTURE),
                                "codex": dict(balance=10, closing=0, expires=FUTURE)})
                with patch.object(conflux_routing, "verify_candidate_catalog",
                                  return_value=(True, "example", None)):
                    q1 = dict(q)
                    select(state, q1, {"x": state})
                self.assertEqual(q1["plan"]["route"]["agent"], "claude")
                state["qualifications"] = [codex_cand]
                with patch.object(conflux_routing, "verify_candidate_catalog",
                                  return_value=(True, "claude-opus-4", None)):
                    with self.assertRaises(Reason) as error:
                        select(state, dict(q, target="out2"), {"x": state})
                self.assertEqual(reason(error.exception), "no_eligible_candidate")


if __name__ == "__main__":
    unittest.main()
