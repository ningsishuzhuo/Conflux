"""N2 targeted tests: wildcard policy materialization, directive model pinning,
paid/resolvedModel checks, mixed-pool fail-closed and [role] task titles."""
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
from conflux_go import _pick_route
from conflux_materialize import (
    prefixed_task_title,
    resolve_directive_model,
)
from conflux_policy import load_policy, requires_paid
from conflux_routing import _fill_trusted_pools, _policy_pool_trust, _pool_billing_tier, select
from conflux_state import Reason, _fix_hint, initial, reason

ROOT = Path(__file__).resolve().parents[1]
FUTURE = 4000000000
NO_SESSION = {"ORCA_AGENT_SESSION_ID": "", "CONFLUX_COORD_HANDLE": ""}


def _route(agent, model, billing="subscription", **kw):
    return dict(agent=agent, profile=kw.pop("profile", "default"), model=model,
                billing=billing, keep_open_default=False, **kw)


def _cache(path, agent, models, cached_at=None, stale=False):
    entry = dict(agent=agent, environment="local", status="ok",
                 cachedAt=int(time.time()) if cached_at is None else cached_at,
                 models=models)
    if stale:
        entry["stale"] = True
    path.write_text(json.dumps({"local:" + agent: entry}), encoding="utf-8")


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


class WildcardMaterializationTests(unittest.TestCase):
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

    def _write(self, routes, pools=None):
        data = {"routes": routes}
        if pools is not None:
            data["pools"] = pools
        self.policy.write_text(json.dumps(data), encoding="utf-8")

    def test_wildcard_expands_catalog_and_literal_wins_duplicate(self):
        _cache(self.cache, "codex", [dict(id="gpt-a", resolvedModel="gpt-a"),
                            dict(id="gpt-b", resolvedModel="real-b")])
        self._write([
            _route("codex", "gpt-*"),
            _route("codex", "gpt-a", "low_cost"),
        ])
        routes, _ = load_policy(self.policy)
        self.assertEqual(set(routes), {("codex", "default", "gpt-a"),
                                       ("codex", "default", "gpt-b")})
        self.assertEqual(routes[("codex", "default", "gpt-a")]["billing"], "low_cost")
        self.assertEqual(routes[("codex", "default", "gpt-b")]["model"], "gpt-b")

    def test_wildcard_whitelist_only_model_and_paid_forbidden(self):
        _cache(self.cache, "codex", [dict(id="gpt-a", resolvedModel="gpt-a")])
        for model in ("GPT-*", "gpt/*", "gpt?*"):
            with self.subTest(model=model):
                self._write([_route("codex", model)])
                with self.assertRaises(ValueError):
                    load_policy(self.policy)
        self._write([_route("co*", "m")])
        with self.assertRaises(ValueError):
            load_policy(self.policy)
        self._write([_route("codex", "gpt-*", "paid")])
        with self.assertRaises(ValueError):
            load_policy(self.policy)

    def test_requires_paid_checks_id_and_resolved_model_and_denies_wildcard(self):
        self.assertTrue(requires_paid("codex", "alias", "claude-opus-4"))
        self.assertTrue(requires_paid("codex", "claude-opus-4", None))
        self.assertTrue(requires_paid("claude", "anything"))
        self.assertFalse(requires_paid("codex", "gpt-6.1-terra"))
        _cache(self.cache, "codex", [dict(id="alias-1", resolvedModel="claude-opus-4")])
        self._write([_route("codex", "alias-*")])
        with self.assertRaises(ValueError):
            load_policy(self.policy)

    def test_offline_or_expired_catalog_fails_closed_without_default(self):
        _cache(self.cache, "codex", [dict(id="gpt-a", resolvedModel="gpt-a")],
               cached_at=int(time.time()) - 99999)
        self._write([_route("codex", "gpt-*")])
        empty = self.home / "empty-bin"
        empty.mkdir()
        with patch.dict(os.environ, {"PATH": str(empty)}):
            with self.assertRaises(ValueError) as error:
                load_policy(self.policy)
        self.assertIn("catalog", str(error.exception))

    def test_mixed_pool_never_trusted_and_paid_fail_closed(self):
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


class DirectiveModelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.policy = self.home / "policy.json"
        self.cache = self.home / "catalog_cache.json"
        self.spec = self.home / "spec.txt"
        self.spec.write_text("task", encoding="utf-8")
        patcher = patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "CONFLUX_CATALOG_CACHE": str(self.cache),
            "CONFLUX_POLICY": str(self.policy), **NO_SESSION})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CONFLUX_ROUTING", None)
        self.policy.write_text(json.dumps({"routes": [
            _route("dsh", "default", "low_cost"),
            _route("codex", "gpt-*", "low_cost"),
        ]}), encoding="utf-8")
        _cache(self.cache, "codex", [dict(id="gpt-a", resolvedModel="gpt-a"),
                            dict(id="gpt-b", resolvedModel="gpt-b-real")])
        # dsh cache entry too
        data = json.loads(self.cache.read_text())
        data["local:dsh"] = dict(agent="dsh", environment="local", status="ok",
                                 cachedAt=int(time.time()),
                                 models=[dict(id="default", resolvedModel="default")])
        self.cache.write_text(json.dumps(data), encoding="utf-8")

    def test_go_directive_hits_catalog_model_and_misses_directive_unmatched(self):
        picked = _pick_route(self.policy, None, "research", "use gpt-b", "")
        self.assertEqual(picked[0], ("codex", "default", "gpt-b"))
        with self.assertRaises(Reason) as error:
            _pick_route(self.policy, None, "research", "use gpt-ghost", "")
        self.assertEqual(reason(error.exception), "directive_unmatched")
        self.assertIn("fix=", _fix_hint("directive_unmatched"))

    def test_go_directive_disabled_by_resolved_model_is_hard_blocked(self):
        prefs = {"version": 1, "rules": [
            dict(agent="codex", model="gpt-b-real", tier="disabled",
                 priority=10, requirePaid=False)]}
        self.assertIsNone(_pick_route(self.policy, prefs, "research", "use gpt-b", ""))

    def test_select_directive_dispatches_catalog_model_and_prefixes_title(self):
        card = dict(goal="g", inputs="i", output="o", evidence="e", risk="low",
                    permission="write", deps=[], role="make", domain="code",
                    difficulty="M", tools=[])
        state = initial(dict(project="p", task="t", run="r", confirmed=True, owner="one",
                             contract="c", nodes={"a": card}, decisions=[], next="a",
                             title="d", budget={"codex": 100}, qualifications=[]))
        q = dict(node="a", action="make", target="out", spec=str(self.spec),
                 authorized=True, pools={"codex": {"unmetered": True}},
                 userDirective="use gpt-b")
        select(state, q, {})
        self.assertEqual(q["plan"]["route"]["model"], "gpt-b")
        self.assertEqual(q["plan"]["requested"]["resolvedModel"], "gpt-b-real")
        self.assertTrue(q["plan"]["title"].startswith("[make] "))

        q2 = dict(node="a", action="make", target="out2", spec=str(self.spec),
                  authorized=True, pools={"codex": {"unmetered": True}},
                  userDirective="use gpt-ghost")
        with self.assertRaises(Reason) as error:
            select(state, q2, {})
        self.assertEqual(reason(error.exception), "directive_unmatched")

    def test_title_prefix_is_idempotent(self):
        self.assertEqual(prefixed_task_title("make", "制作-1"), "[make] 制作-1")
        self.assertEqual(prefixed_task_title("make", "[make] 制作-1"), "[make] 制作-1")
        self.assertEqual(prefixed_task_title("research", "[research] custom"),
                         "[research] custom")


class UnfrozenPaidDirectiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.work = self.home / "work"
        self.work.mkdir()
        self.cache = self.home / "catalog_cache.json"
        self.policy = self.home / "policy.json"
        self.ledger = self.home / "ledger.jsonl"
        self.orca = _fake_orca(
            self.home / "orca",
            "import json\n"
            "print(json.dumps({'dispatchId':'d1','result':{'dispatchId':'d1'}}))\n")
        self.env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                        CONFLUX_CATALOG_CACHE=str(self.cache), **NO_SESSION)
        _cache(self.cache, "claude", [dict(id="example", resolvedModel="example")])

    def _run(self, agent, model, *options):
        return subprocess.run(
            [sys.executable, str(ROOT / "conflux.py"), "dispatch", "--policy",
             str(self.policy), "--agent", agent, "--profile", "default", "--model", model,
             "--cwd", str(self.work), "--orca-bin", str(self.orca),
             "--ledger", str(self.ledger), *options, "--", "--json"],
            capture_output=True, text=True, cwd=str(ROOT), env=self.env)

    def test_paid_user_directive_skips_authorize_paid_and_keeps_disabled_block(self):
        self.policy.write_text(json.dumps({"routes": [
            _route("claude", "example", "paid")]}), encoding="utf-8")
        denied = self._run("claude", "example")
        self.assertEqual(denied.returncode, 2)
        self.assertIn("paid route requires --authorize-paid", denied.stderr)
        ok = self._run("claude", "example", "--user-directive", "user picked claude")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertTrue(self.ledger.is_file())
        prefs = self.home / ".config/conflux/preferences.json"
        prefs.parent.mkdir(parents=True)
        prefs.write_text(json.dumps({"version": 1, "rules": [
            {"agent": "claude", "model": "example", "tier": "disabled",
             "priority": 5, "requirePaid": False}]}), encoding="utf-8")
        self.assertEqual(self._run("claude", "example", "--user-directive", "explicit").returncode, 2)

    def test_resolved_model_requires_paid_authorization(self):
        _cache(self.cache, "codex", [dict(id="alias-1", resolvedModel="claude-opus-4")])
        self.policy.write_text(json.dumps({"routes": [
            _route("codex", "alias-1", "subscription")]}), encoding="utf-8")
        denied = self._run("codex", "alias-1")
        self.assertEqual(denied.returncode, 2)
        self.assertIn("paid route requires --authorize-paid", denied.stderr)
        ok = self._run("codex", "alias-1", "--user-directive", "use claude-opus-4")
        self.assertEqual(ok.returncode, 0, ok.stderr)


if __name__ == "__main__":
    unittest.main()
