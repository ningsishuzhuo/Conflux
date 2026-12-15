import json, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class V21Tests(unittest.TestCase):
    def test_local_baseline_and_catalog_alias(self):
        self._prime_catalog(["codex"])
        self.cli("freeze", **self.freeze)
        cache = self.home / "catalog_cache.json"
        data = json.loads(cache.read_text())
        for m in data["local:codex"]["models"]:
            if m["id"] == "model-a":
                m["resolvedModel"] = "real"
        cache.write_text(json.dumps(data))
        local = self.home / ".config/conflux/preferences.json"
        local.parent.mkdir(parents=True, exist_ok=True)
        extra = self.home / "empty"
        extra.write_text(json.dumps(dict(version=1, rules=[])))
        args = dict(self.write, node="a", action="make", target="out", spec=str(self.spec),
                    authorized=True, candidates=[self._base_candidate()], pools={"x": self._pool()},
                    allowAvoid=False, env_extra={"CONFLUX_PREFERENCES": str(extra)})
        alias = dict(agent="codex", model="model-a", tier="preferred")
        for rule in [dict(alias, tier="disabled"), dict(tier="disabled"), dict(tier="restricted"),
                     dict(tier="avoid"), dict(tier="normal", modes=["terminal"]),
                     dict(tier="normal", requirePaid=True)]:
            with self.subTest(rule=rule):
                local.write_text(json.dumps(dict(version=1, rules=[
                    alias, dict({"agent": "codex", "model": "real"}, **rule)])))
                self.cli("dispatch", True, **args)
        local.write_text(json.dumps(dict(version=1, rules=[alias])))
        self.cli("dispatch", **args)

    def test_trial_after_cold_start(self):
        from conflux_perf import empty_perf, save_perf
        self._prime_catalog(["alpha"])
        self.cli("freeze", **self.freeze)
        root = self.home / ".local/state/conflux/v2"
        perf = dict(empty_perf(), trial_models={'["alpha","alpha-m1"]': 3},
                    total_dispatches=3, trial_dispatches=3, trial_spent=3.0)
        save_perf(root, perf)
        profile = dict(model="alpha-m1", effort="low", cost=1, seconds=10, trial=True)
        args = dict(self.write, node="a", action="make", target="out", spec=str(self.spec),
                    authorized=True, pools={"x": self._pool(agent="alpha", available=True, profiles=[profile])})
        self.cli("dispatch", True, **args, trialBudget=5, trialColdStartCount=100)
        self.cli("dispatch", True, **args, trialBudget=5)
        perf["total_dispatches"] = 79
        save_perf(root, perf)
        self.cli("dispatch", True, **args)
        self.cli("dispatch", True, **args, trialBudget=3)
        self.assertTrue(self.cli("dispatch", **args, trialBudget=4)["trial"])

    def test_catalog_refresh_failure_grace(self):
        from conflux_catalog import discover_catalog, intersect_policy, verify_candidate_catalog
        cache = self.home / "cache"
        now = int(time.time())
        entry = dict(agent="alpha", status="ok", cachedAt=now-11, models=[dict(id="m")])
        cache.write_text(json.dumps({"local:alpha": entry}))
        catalog = discover_catalog(["alpha", "beta"], cache_path=cache, ttl=10,
                                   orca_bin=str(self.home / "secret-missing"))
        diag = intersect_policy([], catalog, ttl=10)["diagnostics"]
        self.assertIn("FileNotFoundError", diag["beta"]["error"])
        self.assertNotIn("secret", json.dumps(diag))
        self.assertTrue(diag["alpha"]["stale"])
        for ts, expected in [(now, True), (now+59, True), (now+60, False)]:
            self.assertEqual(verify_candidate_catalog("alpha", "m", None, None,
                             catalog["alpha"], now=ts, ttl=10)[0], expected)

    def test_identity_regression(self):
        from conflux_perf import empty_perf, record_outcome, evaluate_cell, cell_key
        req = self._base_candidate() | dict(agent="codex", model="model-a", resolvedModel="actual")
        attempt = dict(plan=dict(requested=req), attempt="a")
        perf = empty_perf()
        self.assertFalse(record_outcome(perf, attempt, self.card, dict(result="done")))
        key = cell_key("codex", "model-a", "v1", "high", "local", "code", "make", "M", "chat")
        for i in range(5):
            attempt.update(attempt=str(i), observed=dict(model="actual", effort="high"))
            record_outcome(perf, attempt, self.card, dict(state="passed"), True)
        self.assertLess(evaluate_cell(perf, key)[1], 0)
        for field, value in [("effort","low"), ("environment","remote"), ("mode","terminal"), ("modelVersion","v2")]:
            with self.subTest(field=field):
                attempt.update(attempt=field, observed=dict(model="actual", effort="high") | {field:value})
                record_outcome(perf, attempt, self.card, dict(result="done"))
                record_outcome(perf, attempt, self.card, dict(state="passed"), True)
                self.assertFalse(record_outcome(perf, attempt, self.card, dict(state="passed"), True))
                self.assertEqual(list(perf["cells"].values())[-1]["state"], "reverify")
        attempt.update(attempt="drift", observed=dict(model="actual", effort="high"))
        req["effort"] = "low"
        record_outcome(perf, attempt, self.card, dict(result="done"))
        record_outcome(perf, attempt, self.card, dict(state="passed"), True)
        self.assertEqual(perf["cells"][key]["state"], "reverify")
        self.assertEqual(perf["cells"][key]["samples"], 5)
        self.assertEqual(perf["cells"][key]["driftCount"], 1)
        record_outcome(perf, attempt, self.card, dict(majorError=True))
        self.assertFalse(evaluate_cell(perf, key)[0])

    def test_mode_regression(self):
        self._prime_catalog(["alpha"])
        self.cli("freeze", **self.freeze)
        profiles = [dict(mode=m, effort="low", seconds=5, cost=c) for m,c in [("chat",1),("terminal",5)]]
        path = self.home / "pref"
        path.write_text(json.dumps(dict(version=1,rules=[dict(agent="alpha",tier="normal",modes=["chat"])])))
        self.cli("dispatch", **self.write, node="a", action="make", target="out", spec=str(self.spec),
                 authorized=True, pools={"x": self._pool(agent="alpha",available=True,profiles=profiles)},
                 env_extra={"CONFLUX_PREFERENCES":str(path)})

    def test_grant_regression(self):
        self._prime_catalog(["codex"])
        self.cli("freeze", **self.freeze)
        path = self.home / "pref"
        path.write_text(json.dumps(dict(version=1,rules=[dict(agent="codex",effort="high",tier="restricted")])))
        for extra in [dict(paid={"authorized":True}), dict(restrictedAuthorized=True), dict(paid=None), dict(effort=None)]:
            with self.subTest(extra=extra):
                self.cli("dispatch", True, **self.write, node="a", action="make", target="out", spec=str(self.spec),
                         authorized=True, pools={"x": self._pool()}, candidates=[self._base_candidate(effort=extra.pop("effort","high"))],
                         env_extra={"CONFLUX_PREFERENCES":str(path)}, **extra)

        grant = dict(self.write, authorized=True, run="r", node="a", route=["codex","m1","model-a"],
                     channel="c1", effort="high", environment="local", mode="chat")
        self.cli("dispatch", **self.write, node="a", action="make", target="out", spec=str(self.spec),
                 authorized=True, pools={"x": self._pool()}, candidates=[self._base_candidate()],
                 env_extra={"CONFLUX_PREFERENCES":str(path)}, restrictedAuthorized=grant)

    def setUp(self):
        os.environ.pop("ORCA_AGENT_SESSION_ID", None)
        os.environ.pop("CONFLUX_COORD_HANDLE", None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.key = dict(project="p", task="t", run="r")
        self.write = dict(owner="one", epoch=1, version=1)
        self.card = dict(goal="g", inputs="v1", output="o", evidence="e", risk="low",
                         permission="read", deps=[], role="make", domain="code", difficulty="M")
        self.freeze = dict(owner="one", confirmed=True, contract="secret", nodes={"a": self.card},
                           next="review", title="demo", budget={"x": 100, "y": 100},
                           decisions=["no publish"])
        self.policy_path = self.home / "policy.json"
        self.policy_path.write_text(json.dumps({"routes": [
            {"agent": "codex", "profile": "default", "model": "default", "billing": "subscription", "keep_open_default": False},
            {"agent": "codex", "profile": "terra", "model": "gpt-6.1-terra", "billing": "subscription", "keep_open_default": False},
            {"agent": "codex", "profile": "m1", "model": "model-a", "billing": "subscription", "keep_open_default": False},
            {"agent": "codex", "profile": "m2", "model": "model-b", "billing": "subscription", "keep_open_default": False},
            {"agent": "dsh", "profile": "default", "model": "default", "billing": "low_cost", "keep_open_default": False},
            {"agent": "dsh", "profile": "m1", "model": "[\"prov\",\"fast\"]", "billing": "low_cost", "keep_open_default": False},
            {"agent": "antigravity", "profile": "m1", "model": "anti-m1", "billing": "subscription", "keep_open_default": False},
            {"agent": "antigravity", "profile": "opus", "model": "claude-opus-test", "billing": "paid", "keep_open_default": False},
            {"agent": "claude", "profile": "default", "model": "claude-m1", "billing": "paid", "keep_open_default": False},
            {"agent": "alpha", "profile": "m1", "model": "alpha-m1", "billing": "subscription", "keep_open_default": False},
        ]}), encoding="utf-8")
        self.spec = self.home / "spec.md"
        self.spec.write_text("read only task", encoding="utf-8")
        self.calls = self.home / "calls"
        self.model_calls = self.home / "model_calls"
        self._install_fake_orca()

    def _install_fake_orca(self):
        from test_dispatch import fake_orca
        fake_orca(self.home / "orca", """import sys, json, os, pathlib, time
root = pathlib.Path(__file__).parent
if sys.argv[1:3] == ['agent', 'models']:
    agent = sys.argv[sys.argv.index('--agent') + 1]
    markers = root / 'model_calls'
    markers.mkdir(exist_ok=True)
    name = agent + '-' + str(os.getpid()) + '-' + str(time.time_ns())
    (markers / name).write_text(agent, encoding='utf-8')
    catalogs = {
        'codex': [
            {'id': 'gpt-6.1-terra', 'label': 'GPT 6.1 Terra', 'isDefault': False,
             'efforts': [{'value': 'low'}, {'value': 'medium'}, {'value': 'high'}], 'defaultEffort': 'medium'},
            {'id': 'model-a', 'label': 'Model A', 'isDefault': True,
             'efforts': [{'value': 'low'}, {'value': 'high'}], 'defaultEffort': 'low'},
            {'id': 'model-b', 'label': 'Model B', 'isDefault': False,
             'efforts': [{'value': 'low'}, {'value': 'medium'}]},
            {'id': 'unlisted-new', 'label': 'Unlisted', 'isDefault': False,
             'efforts': [{'value': 'high'}]},
        ],
        'dsh': [
            {'id': '["prov","fast"]', 'label': 'Fast', 'isDefault': False,
             'efforts': [{'value': 'off'}, {'value': 'high'}]},
        ],
        'antigravity': [
            {'id': 'anti-m1', 'label': 'Anti M1', 'isDefault': True,
             'efforts': [{'value': 'medium'}, {'value': 'high'}]},
            {'id': 'anti-unknown-effort', 'label': 'Unknown Effort', 'isDefault': False,
             'efforts': [], 'effortsKnown': False},
            {'id': 'claude-opus-test', 'label': 'Opus Test', 'isDefault': False,
             'efforts': [{'value': 'medium'}]},
        ],
        'claude': [
            {'id': 'claude-m1', 'label': 'Claude M1', 'resolvedModel': 'claude-m1-v2',
             'efforts': [{'value': 'medium'}], 'chatEfforts': [{'value': 'ultracode'}]},
        ],
        'alpha': [
            {'id': 'alpha-m1', 'label': 'Alpha M1', 'efforts': [{'value': 'low'}, {'value': 'high'}]},
        ],
    }
    print(json.dumps({'ok': True, 'result': {
        'agent': agent, 'origin': 'probe', 'fetchedAt': 1797052357707,
        'models': catalogs.get(agent, [])}}))
    sys.exit(0)
p = root / 'calls'
with p.open('a') as f:
    print(json.dumps(sys.argv[1:]), file=f)
n = len(p.read_text().splitlines())
out = {'result': {'dispatchId': f'live{n}', 'runtimeMode': 'chat'}}
if '--model' in sys.argv:
    out['result']['resolvedModel'] = sys.argv[sys.argv.index('--model') + 1]
if '--effort' in sys.argv:
    out['result']['effort'] = sys.argv[sys.argv.index('--effort') + 1]
print(json.dumps(out))
""")

    def env(self, extra=None):
        e = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                 PATH=str(self.home) + os.pathsep + os.environ["PATH"],
                 CONFLUX_POLICY=str(self.policy_path),
                 CONFLUX_LEDGER=str(self.home / "ledger.jsonl"),
                 CONFLUX_CATALOG_CACHE=str(self.home / "catalog_cache.json"))
        if extra:
            e.update(extra)
        return e

    def cli(self, op, bad=False, env_extra=None, **kw):
        if op == "freeze" and not bad and "qualifications" not in kw and "protocol" not in kw:
            from test_v2 import seed_legacy
            seed_legacy(self, **kw)
            op, kw = "status", {"run": kw.get("run", self.key["run"])}
        p = subprocess.run([sys.executable, str(ROOT / "conflux.py"), "v2", op],
                           input=json.dumps(self.key | kw), text=True, capture_output=True, encoding="utf-8",
                           env=self.env(env_extra))
        self.assertEqual(p.returncode, 2 if bad else 0, p.stderr)
        return p.stdout if op in ("progress", "handoff") or bad else json.loads(p.stdout)

    def _base_candidate(self, **over):
        c = dict(route=["codex", "m1", "model-a"], pool="x", channel="c1", available=True,
                 allowed=True, local=True, tools=[], ability=["make", "code", "M"],
                 permissions=["read"], risks=["low"], cost=2, seconds=10, quality=5,
                 effort="high", environment="local", mode="chat", modelVersion="v1")
        c.update(over)
        return c

    def _pool(self, **over):
        p = dict(balance=50, closing=2, expires=4000000000)
        p.update(over)
        return p

    def _prime_catalog(self, agents=None):
        return self.cli("catalog", agents=agents or ["codex", "dsh", "antigravity", "claude", "alpha"])

    def test_no_codex_tiebreaker(self):
        self._prime_catalog(["alpha", "codex"])
        self.cli("freeze", **self.freeze)
        # Identical cost/seconds/free: alpha comes before codex lexicographically,
        # proving there is NO hardcoded agent != "codex" tiebreaker.
        c_alpha = self._base_candidate(route=["alpha", "m1", "alpha-m1"], pool="x", channel="c1", effort="low")
        c_codex = self._base_candidate(route=["codex", "m1", "model-a"], pool="y", channel="c2", effort="low")
        res = self.cli("dispatch", **self.write, node="a", action="make", target="out",
                       spec=str(self.spec), authorized=True,
                       candidates=[c_codex, c_alpha],
                       pools={"x": self._pool(), "y": self._pool()})
        self.assertEqual(res["agent"], "alpha")

    def test_catalog_fail_closed_expired_stale_and_no_request_injection(self):
        self.cli("freeze", **self.freeze)
        cand = self._base_candidate(route=["codex", "m1", "model-a"], effort="high")
        # 1. Missing catalog -> explicit tier MUST be rejected (fail-closed)
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out",
                 spec=str(self.spec), authorized=True, candidates=[cand],
                 pools={"x": self._pool()})
        # 2. Request-injected q.catalog MUST be rejected
        forged = {"local:codex": {"agent": "codex", "status": "ok", "cachedAt": int(time.time()),
                                  "models": [{"id": "model-a", "efforts": ["high"]}]}}
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out",
                 spec=str(self.spec), authorized=True, candidates=[cand],
                 pools={"x": self._pool()}, catalog=forged)
        # 3. Expired catalog -> MUST be rejected
        cache_path = self.home / "catalog_cache.json"
        cache_path.write_text(json.dumps({
            "local:codex": {"agent": "codex", "environment": "local", "status": "ok",
                            "cachedAt": int(time.time()) - 9999,
                            "models": [{"id": "model-a", "efforts": ["high"]}]}
        }), encoding="utf-8")
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out",
                 spec=str(self.spec), authorized=True, candidates=[cand],
                 pools={"x": self._pool()})
        # 4. Stale catalog -> MUST be rejected
        cache_path.write_text(json.dumps({
            "local:codex": {"agent": "codex", "environment": "local", "status": "ok",
                            "cachedAt": int(time.time()), "stale": True,
                            "models": [{"id": "model-a", "efforts": ["high"]}]}
        }), encoding="utf-8")
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out",
                 spec=str(self.spec), authorized=True, candidates=[cand],
                 pools={"x": self._pool()})
        # 5. Fresh catalog via preflight succeeds
        self._prime_catalog(["codex"])
        ok = self.cli("dispatch", **self.write, node="a", action="make", target="out",
                      spec=str(self.spec), authorized=True, candidates=[cand],
                      pools={"x": self._pool()})
        self.assertEqual(ok["model"], "model-a")

    def test_catalog_discovery_ttl_and_exact_policy_intersection(self):
        res1 = self.cli("catalog", agents=["codex", "dsh", "claude"])
        self.assertIn("verified", res1)
        # Slim default: unauthorized models are counted, not listed in full.
        self.assertNotIn("discovered_unlisted", res1)
        self.assertGreaterEqual(res1["discovered_unlisted_count"], 1)
        self.assertEqual(len(list(self.model_calls.iterdir())), 3)
        # Second call hits TTL cache: no additional orca agent models calls
        res2 = self.cli("catalog", agents=["codex", "dsh", "claude"])
        self.assertEqual(res2["discovered_unlisted_count"], res1["discovered_unlisted_count"])
        self.assertEqual(len(list(self.model_calls.iterdir())), 3)
        # Unlisted model is NEVER auto-authorized for dispatch
        self.cli("freeze", **self.freeze)
        bad_cand = self._base_candidate(route=["codex", "m1", "unlisted-new"], effort="high")
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out",
                 spec=str(self.spec), authorized=True, candidates=[bad_cand],
                 pools={"x": self._pool()})
        # Invalid effort not in catalog is rejected when catalog is cached
        bad_effort = self._base_candidate(route=["codex", "m1", "model-a"], effort="ultra")
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out",
                 spec=str(self.spec), authorized=True, candidates=[bad_effort],
                 pools={"x": self._pool()})
        # Valid effort succeeds and passes --model and --effort
        good_cand = self._base_candidate(route=["codex", "m1", "model-a"], effort="high")
        ok = self.cli("dispatch", **self.write, node="a", action="make", target="out",
                      spec=str(self.spec), authorized=True, candidates=[good_cand],
                      pools={"x": self._pool()})
        self.assertEqual(ok["agent"], "codex")
        argv = json.loads(self.calls.read_text().splitlines()[0])
        self.assertIn("--model", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "model-a")
        self.assertIn("--effort", argv)
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        # Default model never sends --effort and marks unmeasured
        self.write.update(version=ok["version"])
        state = self.cli("status", private=True)
        plan = state["nodes"]["a"]["attempts"][0]["plan"]
        self.assertEqual(plan["requested"]["model"], "model-a")
        self.assertEqual(plan["requested"]["effort"], "high")
        self.assertEqual(state["nodes"]["a"]["attempts"][0]["observed"]["model"], "model-a")

    def test_default_model_never_sends_effort_or_masquerades(self):
        self.cli("freeze", **self.freeze)
        bad_default = self._base_candidate(route=["codex", "default", "default"], effort="low")
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out",
                 spec=str(self.spec), authorized=True, candidates=[bad_default],
                 pools={"x": self._pool()})
        good_default = self._base_candidate(route=["codex", "default", "default"])
        good_default.pop("effort")
        good_default.pop("modelVersion")
        res = self.cli("dispatch", **self.write, node="a", action="make", target="out",
                       spec=str(self.spec), authorized=True, candidates=[good_default],
                       pools={"x": self._pool()})
        argv = json.loads(self.calls.read_text().splitlines()[0])
        self.assertNotIn("--model", argv)
        self.assertNotIn("--effort", argv)
        state = self.cli("status", private=True)
        plan = state["nodes"]["a"]["attempts"][0]["plan"]
        self.assertEqual(plan["requested"]["model"], "default")
        self.assertIsNone(plan["requested"]["effort"])
        self.assertEqual(plan["modelVersion"], "unmeasured-default")

    def test_personal_preferences_merge_and_enforcement(self):
        self._prime_catalog(["codex", "dsh", "alpha"])
        base = {"version": 1, "rules": [
            {"agent": "codex", "model": "model-a", "effort": "high", "tier": "preferred", "priority": 1},
            {"agent": "codex", "model": "model-b", "effort": "low", "tier": "avoid"},
            {"agent": "codex", "model": "gpt-6.1-terra", "effort": "low", "tier": "disabled"},
            {"agent": "dsh", "model": "[\"prov\",\"fast\"]", "effort": "high", "tier": "normal", "modes": ["chat"]},
            {"agent": "alpha", "model": "alpha-m1", "effort": "high", "tier": "restricted", "requirePaid": True},
        ]}
        override = {"version": 1, "rules": [
            {"agent": "codex", "model": "model-a", "effort": "low", "tier": "preferred", "priority": 2},
        ]}
        merged = self.cli("merge-prefs", base=base, override=override)
        self.assertEqual(len(merged["rules"]), 6)
        prefs_path = self.home / "preferences.json"
        prefs_path.write_text(json.dumps(merged), encoding="utf-8")
        self.cli("freeze", **self.freeze)
        # disabled is strictly rejected even as the sole candidate
        c_disabled = self._base_candidate(route=["codex", "terra", "gpt-6.1-terra"], effort="low", cost=1, seconds=1)
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out",
                 spec=str(self.spec), authorized=True, candidates=[c_disabled],
                 pools={"x": self._pool()}, env_extra={"CONFLUX_PREFERENCES": str(prefs_path)})
        # default cannot bypass an agent's disabled rule
        c_default_bypass = self._base_candidate(route=["codex", "default", "default"], cost=1, seconds=1)
        c_default_bypass.pop("effort")
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out",
                 spec=str(self.spec), authorized=True, candidates=[c_default_bypass],
                 pools={"x": self._pool()}, env_extra={"CONFLUX_PREFERENCES": str(prefs_path)})
        # modes: ["chat"] blocks terminal mode
        c_dsh_term = self._base_candidate(route=["dsh", "m1", "[\"prov\",\"fast\"]"], effort="high",
                                          mode="terminal", poolQualified=True)
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out",
                 spec=str(self.spec), authorized=True, candidates=[c_dsh_term],
                 pools={"x": self._pool()}, env_extra={"CONFLUX_PREFERENCES": str(prefs_path)})
        # restricted + requirePaid blocks even subscription route without paid grant
        c_rest = self._base_candidate(route=["alpha", "m1", "alpha-m1"], effort="high")
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out",
                 spec=str(self.spec), authorized=True, candidates=[c_rest],
                 pools={"x": self._pool()}, env_extra={"CONFLUX_PREFERENCES": str(prefs_path)})
        # avoid loses to normal even when cheaper, and serves as fallback when sole candidate
        c_avoid = self._base_candidate(route=["codex", "m2", "model-b"], effort="low", cost=1, seconds=1)
        c_norm = self._base_candidate(route=["alpha", "m1", "alpha-m1"], effort="low", cost=2, seconds=10, pool="y", channel="c2")
        res_non_avoid = self.cli("dispatch", **self.write, node="a", action="make", target="out",
                                 spec=str(self.spec), authorized=True, candidates=[c_avoid, c_norm],
                                 pools={"x": self._pool(), "y": self._pool()},
                                 env_extra={"CONFLUX_PREFERENCES": str(prefs_path)})
        self.assertEqual(res_non_avoid["agent"], "alpha")
        # avoid succeeds as fallback when no other candidate is eligible
        self.key["run"] = "r-avoid-fallback"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        res_avoid = self.cli("dispatch", **self.write, node="a", action="make", target="out-fb",
                             spec=str(self.spec), authorized=True, candidates=[c_avoid],
                             pools={"x": self._pool()}, env_extra={"CONFLUX_PREFERENCES": str(prefs_path)})
        self.assertEqual(res_avoid["model"], "model-b")
        self.assertIn("避让兜底", res_avoid["reason"])
        # preferred beats slightly cheaper normal when resources are close
        self.key["run"] = "r-pref-close"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        c_pref = self._base_candidate(route=["codex", "m1", "model-a"], effort="high", cost=3, seconds=15)
        res = self.cli("dispatch", **self.write, node="a", action="make", target="out-pref",
                       spec=str(self.spec), authorized=True, candidates=[c_norm, c_pref],
                       pools={"x": self._pool(), "y": self._pool()},
                       env_extra={"CONFLUX_PREFERENCES": str(prefs_path)})
        self.assertEqual(res["agent"], "codex")
        # preferred does NOT override fast-burning pool pressure (cross-pool healthy pool wins!)
        self.key["run"] = "r-pref-pressure"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        now = int(time.time())
        fast_pool = dict(balance=15, closing=2, capacity=100, windowSeconds=18000,
                         resetAt=now + 14400, expires=now + 14400)
        healthy_pool = dict(balance=80, closing=2, capacity=100, windowSeconds=18000,
                            resetAt=now + 14400, expires=now + 14400)
        res_cross = self.cli("dispatch", **self.write, node="a", action="make", target="out-cross",
                             spec=str(self.spec), authorized=True, candidates=[c_pref, c_norm],
                             pools={"x": fast_pool, "y": healthy_pool},
                             env_extra={"CONFLUX_PREFERENCES": str(prefs_path)})
        self.assertEqual(res_cross["agent"], "alpha")
        # history perf boost on normal NEVER overrides user's preferred on equal resources
        from conflux_perf import cell_key, load_perf, save_perf
        state_root = self.home / ".local/state/conflux/v2"
        perf = load_perf(state_root)
        ck_norm = cell_key("alpha", "alpha-m1", "v1", "low", "local", "code", "make", "M")
        perf["cells"][ck_norm] = dict(samples=10, passed=10, failed=0, majorErrors=0, reworkCount=0,
                                      totalSeconds=50.0, totalCost=20.0, state="active", lastSeen=now)
        save_perf(state_root, perf)
        self.key["run"] = "r-pref-vs-history"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        c_pref_eq = self._base_candidate(route=["codex", "m1", "model-a"], effort="high", cost=2, seconds=10)
        res_hist = self.cli("dispatch", **self.write, node="a", action="make", target="out-hist",
                            spec=str(self.spec), authorized=True, candidates=[c_norm, c_pref_eq],
                            pools={"x": self._pool(), "y": self._pool()},
                            env_extra={"CONFLUX_PREFERENCES": str(prefs_path)})
        self.assertEqual(res_hist["agent"], "codex")

    def test_pools_only_auto_enumerates_exact_profiles_and_blocks_default_bypass(self):
        self._prime_catalog(["codex"])
        prefs_path = self.home / "terra_prefs.json"
        prefs_path.write_text(json.dumps({"version": 1, "rules": [
            {"agent": "codex", "model": "gpt-6.1-terra", "effort": "high", "tier": "preferred", "priority": 1},
            {"agent": "codex", "model": "model-a", "tier": "avoid"},
            {"agent": "codex", "model": "model-b", "tier": "disabled"},
        ]}), encoding="utf-8")
        self.cli("freeze", **self.freeze)
        pools = {"x": dict(agent="codex", available=True, cost=2, seconds=30,
                           balance=50, closing=2, expires=4000000000)}
        res = self.cli("dispatch", **self.write, node="a", action="make", target="out",
                       spec=str(self.spec), authorized=True, pools=pools,
                       env_extra={"CONFLUX_PREFERENCES": str(prefs_path)})
        self.assertEqual(res["agent"], "codex")
        self.assertEqual(res["model"], "gpt-6.1-terra")
        self.assertEqual(res["effort"], "high")
        # If all exact codex models are disabled, MUST NOT downgrade to ("codex", "default", "default")
        prefs_all_disabled = self.home / "all_disabled.json"
        prefs_all_disabled.write_text(json.dumps({"version": 1, "rules": [
            {"agent": "codex", "model": "gpt-6.1-terra", "tier": "disabled"},
            {"agent": "codex", "model": "model-a", "tier": "disabled"},
            {"agent": "codex", "model": "model-b", "tier": "disabled"},
        ]}), encoding="utf-8")
        self.key["run"] = "r-no-downgrade"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out2",
                 spec=str(self.spec), authorized=True, pools=pools,
                 env_extra={"CONFLUX_PREFERENCES": str(prefs_all_disabled)})
        # When NO exact policy is configured for codex (only default), original default remains compatible without catalog
        default_only_policy = self.home / "default_only_policy.json"
        default_only_policy.write_text(json.dumps({"routes": [
            {"agent": "codex", "profile": "default", "model": "default", "billing": "subscription", "keep_open_default": False},
        ]}), encoding="utf-8")
        (self.home / "catalog_cache.json").unlink()
        self.key["run"] = "r-default-compat"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        res_def = self.cli("dispatch", **self.write, node="a", action="make", target="out3",
                           spec=str(self.spec), authorized=True, pools=pools,
                           env_extra={"CONFLUX_POLICY": str(default_only_policy)})
        self.assertEqual(res_def["model"], "default")
        self.assertIsNone(res_def["effort"])

    def test_dedup_reserves_burn_rate_cross_pool_and_429_gate(self):
        self._prime_catalog(["codex", "alpha"])
        self.cli("freeze", **self.freeze)
        now = int(time.time())
        # Pool x has reserves dict + closing: must NOT double-count closing!
        # balance=10, closing=2, reserves={coordinate:2, review:1, recovery:1, closing:2} -> total reserve = max(2, 2+1+1) = 4, free = 6
        p_dedup = dict(balance=10, closing=2, reserves={"coordinate": 2, "review": 1, "recovery": 1, "closing": 2},
                       expires=now + 3600)
        c_x = self._base_candidate(route=["codex", "m1", "model-a"], pool="x", cost=5, seconds=10)
        # If double-counted (2+2+1+1=6), free would be 4 < 5 and fail; with dedup free=6 >= 5!
        res = self.cli("dispatch", **self.write, node="a", action="make", target="out",
                       spec=str(self.spec), authorized=True, candidates=[c_x],
                       pools={"x": p_dedup})
        self.assertEqual(res["agent"], "codex")

        # Test cross-pool soft preference when pool x is burning fast vs healthy pool y
        self.key["run"] = "r2"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        fast_pool = dict(balance=15, closing=2, capacity=100, windowSeconds=18000,
                         resetAt=now + 14400, expires=now + 14400)  # 85% used in 20% of window -> burning fast!
        healthy_pool = dict(balance=80, closing=2, capacity=100, windowSeconds=18000,
                            resetAt=now + 14400, expires=now + 14400)
        c1 = self._base_candidate(route=["codex", "m1", "model-a"], pool="x", channel="c1", cost=2, seconds=10)
        c2 = self._base_candidate(route=["alpha", "m1", "alpha-m1"], pool="y", channel="c2", cost=2, seconds=10)
        res2 = self.cli("dispatch", **self.write, node="a", action="make", target="out2",
                        spec=str(self.spec), authorized=True, candidates=[c1, c2],
                        pools={"x": fast_pool, "y": healthy_pool})
        self.assertEqual(res2["agent"], "alpha")

        # Clear advantage can still stay in fast-burning pool (soft preference, not hard block)
        self.key["run"] = "r2b"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        c_clear = self._base_candidate(route=["codex", "m1", "model-a"], pool="x", channel="c1",
                                       cost=1, seconds=5, cacheReuseCredit=0.5)
        c_slow = self._base_candidate(route=["alpha", "m1", "alpha-m1"], pool="y", channel="c2",
                                      cost=70, seconds=60)
        res2b = self.cli("dispatch", **self.write, node="a", action="make", target="out2b",
                         spec=str(self.spec), authorized=True, candidates=[c_clear, c_slow],
                         pools={"x": fast_pool, "y": healthy_pool})
        self.assertEqual(res2b["agent"], "codex")

        # 429 rateLimitUntil blocks pool
        self.key["run"] = "r3"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        p_429 = dict(balance=50, closing=2, expires=now + 3600, rateLimitUntil=now + 600)
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out3",
                 spec=str(self.spec), authorized=True, candidates=[c1],
                 pools={"x": p_429})

    def test_perf_lifecycle_trial_budget_major_error_and_progress_display(self):
        # Trial budget required & <= 5%, major error suspends isolated cell, no receipt+accept double count,
        # >=5 samples enables bounded perf boost, and progress displays model/effort + selection basis.
        self._prime_catalog(["codex", "alpha"])
        self.cli("freeze", **self.freeze)
        c_trial = self._base_candidate(route=["alpha", "m1", "alpha-m1"], pool="x", channel="c1",
                                       effort="low", trial=True, cost=1, seconds=5)
        c_norm = self._base_candidate(route=["codex", "m1", "model-a"], pool="y", channel="c2",
                                      effort="high", cost=2, seconds=10)
        # With 0 normal dispatches and no trialBudget, trial is NOT allowed
        res = self.cli("dispatch", **self.write, node="a", action="make", target="out",
                       spec=str(self.spec), authorized=True, candidates=[c_trial, c_norm],
                       pools={"x": self._pool(), "y": self._pool()})
        self.assertEqual(res["agent"], "codex")
        # Progress shows model/effort tier and selection basis, creates no extra files
        files_before = sorted(self.home.rglob("*"))
        table = self.cli("progress")
        self.assertEqual(files_before, sorted(self.home.rglob("*")))
        self.assertIn("model-a", table)
        self.assertIn("high", table)
        self.assertIn("依据", table)
        # Major error on receipt suspends that exact isolated cell; subsequent accept MUST NOT double-count sample!
        self.write.update(version=res["version"])
        rec = self.cli("receipt", **self.write, node="a", attempt=res["attempt"],
                       dispatch=res["dispatch"], message="m1", result="done",
                       stopped=True, evidence="bad", actual=2, majorError=True)
        self.write.update(version=rec["version"])
        self.cli("accept", **self.write, node="a", state="returned", evidence="bad-accept")
        perf_after = self.cli("perf")
        v1_cells = [v for k, v in perf_after["cells"].items() if '"v1"' in k and '"model-a"' in k]
        self.assertEqual(len(v1_cells), 1)
        self.assertEqual(v1_cells[0]["samples"], 1)
        self.assertEqual(v1_cells[0]["state"], "suspended")
        # Start a new run: the suspended cell (codex, model-a, v1, high, local, code, make, M) is excluded!
        self.key["run"] = "r2"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out2",
                 spec=str(self.spec), authorized=True, candidates=[c_norm],
                 pools={"y": self._pool()})
        legacy = c_norm | dict(mode=None)
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out2",
                 spec=str(self.spec), authorized=True, candidates=[legacy], pools={"y": self._pool()})
        # Different version (v2) is isolated and NOT suspended; triggers drift reverify on outcome!
        c_v2 = c_norm | dict(modelVersion="v2")
        res_v2 = self.cli("dispatch", **self.write, node="a", action="make", target="out2",
                          spec=str(self.spec), authorized=True, candidates=[c_v2],
                          pools={"y": self._pool()})
        self.assertEqual(res_v2["agent"], "codex")
        self.write.update(version=res_v2["version"])
        rec2 = self.cli("receipt", **self.write, node="a", attempt=res_v2["attempt"],
                        dispatch=res_v2["dispatch"], message="m2", result="done",
                        stopped=True, evidence="ok", actual=2)
        self.write.update(version=rec2["version"])
        acc2 = self.cli("accept", **self.write, node="a", state="passed", screen=True,
                        independent=True, review="APPROVE", evidence="ok")
        # Second accept (void) on same attempt MUST NOT double-count samples
        self.write.update(version=acc2["version"])
        self.cli("accept", **self.write, node="a", state="void", evidence="late-void")
        perf_state = self.cli("perf")
        v2_cells = [v for k, v in perf_state["cells"].items() if '"v2"' in k]
        self.assertEqual(len(v2_cells), 1)
        self.assertEqual(v2_cells[0]["state"], "reverify")
        self.assertEqual(v2_cells[0]["samples"], 1)

    def test_perf_min_five_samples_and_trial_budget_cap(self):
        from conflux_perf import cell_key, empty_perf, evaluate_cell, record_dispatch, trial_allowed
        perf = empty_perf()
        ck = cell_key("codex", "model-a", "v1", "high", "local", "code", "make", "M")
        # < 5 samples: no reordering adjustment
        perf["cells"][ck] = dict(samples=4, passed=4, failed=0, majorErrors=0, reworkCount=0,
                                 totalSeconds=20.0, totalCost=8.0, state="new", lastSeen=0)
        ok, delta, state = evaluate_cell(perf, ck)
        self.assertTrue(ok)
        self.assertEqual(delta, 0.0)
        # >= 5 samples and active: bounded adjustment within [-0.15, 0.15]
        perf["cells"][ck].update(samples=5, passed=5, state="active")
        ok, delta, state = evaluate_cell(perf, ck)
        self.assertTrue(ok)
        self.assertLess(delta, 0.0)
        self.assertGreaterEqual(delta, -0.15)
        # Trial budget REQUIRED, strictly <= 5%, never force-fills at 0, opens at 19 normal dispatches
        card_low = dict(risk="low")
        card_high = dict(risk="high")
        sub_pol = dict(billing="subscription")
        paid_pol = dict(billing="paid")
        self.assertFalse(trial_allowed(perf, card_low, sub_pol, 1.0, trial_budget=5.0))
        for _ in range(19):
            record_dispatch(perf, False, 1.0)
        # Missing or non-positive trial_budget is rejected!
        self.assertFalse(trial_allowed(perf, card_low, sub_pol, 1.0))
        self.assertFalse(trial_allowed(perf, card_low, sub_pol, 1.0, trial_budget=0))
        # max_ratio > 5% is rejected!
        self.assertFalse(trial_allowed(perf, card_low, sub_pol, 1.0, max_ratio=0.1, trial_budget=5.0))
        # Valid independent budget within 5% succeeds
        self.assertTrue(trial_allowed(perf, card_low, sub_pol, 1.0, trial_budget=1.5))
        self.assertFalse(trial_allowed(perf, card_low, sub_pol, 2.0, trial_budget=1.5))
        self.assertFalse(trial_allowed(perf, card_high, sub_pol, 1.0, trial_budget=5.0))
        self.assertFalse(trial_allowed(perf, card_low, paid_pol, 1.0, trial_budget=5.0))
        record_dispatch(perf, True, 1.0)
        # Second trial immediately blocked (would be 2/21 > 5%)
        self.assertFalse(trial_allowed(perf, card_low, sub_pol, 1.0, trial_budget=5.0))

    def test_usage_preflight_auto_discovers_catalog_with_ttl(self):
        # Without calling `conflux v2 catalog` first, `usage --preflight` auto-discovers catalog via TTL!
        self.assertFalse((self.home / "catalog_cache.json").exists())
        p = subprocess.run(
            [sys.executable, str(ROOT / "conflux.py"), "usage",
             "--ledger", str(self.home / "ledger.jsonl"),
             "--preflight", "--policy", str(self.policy_path)],
            text=True, capture_output=True, encoding="utf-8", env=self.env(),
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertIn("policy_routes", data)
        self.assertIn("catalog_intersection", data)
        # Slim default: count only; --with-unlisted expands the full array.
        self.assertNotIn("discovered_unlisted", data["catalog_intersection"])
        self.assertGreaterEqual(data["catalog_intersection"]["discovered_unlisted_count"], 1)
        first_count = len(list(self.model_calls.iterdir()))
        self.assertGreater(first_count, 0)
        # Second preflight hits TTL cache without re-invoking orca agent models
        p2 = subprocess.run(
            [sys.executable, str(ROOT / "conflux.py"), "usage",
             "--ledger", str(self.home / "ledger.jsonl"),
             "--preflight", "--policy", str(self.policy_path)],
            text=True, capture_output=True, encoding="utf-8", env=self.env(),
        )
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertEqual(len(list(self.model_calls.iterdir())), first_count)
        # --with-unlisted expands the full discovered array from the same cache.
        p3 = subprocess.run(
            [sys.executable, str(ROOT / "conflux.py"), "usage",
             "--ledger", str(self.home / "ledger.jsonl"),
             "--preflight", "--with-unlisted", "--policy", str(self.policy_path)],
            text=True, capture_output=True, encoding="utf-8", env=self.env(),
        )
        self.assertEqual(p3.returncode, 0, p3.stderr)
        expanded = json.loads(p3.stdout)["catalog_intersection"]
        self.assertIn("unlisted-new", [m["id"] for m in expanded["discovered_unlisted"]])
        self.assertEqual(expanded["discovered_unlisted_count"], len(expanded["discovered_unlisted"]))
        self.assertEqual(len(list(self.model_calls.iterdir())), first_count)

    def test_effort_difficulty_conservative_order_and_no_lex_high(self):
        self._prime_catalog(["codex", "dsh", "alpha"])
        # Restrict policy to single exact codex model with [low, medium, high] to test S vs M cleanly
        terra_policy = self.home / "terra_policy.json"
        terra_policy.write_text(json.dumps({"routes": [
            {"agent": "codex", "profile": "terra", "model": "gpt-6.1-terra", "billing": "subscription", "keep_open_default": False},
            {"agent": "dsh", "profile": "m1", "model": "[\"prov\",\"fast\"]", "billing": "low_cost", "keep_open_default": False},
        ]}), encoding="utf-8")
        pools_codex = {"x": dict(agent="codex", available=True, cost=2, seconds=30,
                                 balance=50, closing=2, expires=4000000000)}
        # 1. S difficulty with no per-effort data picks conservative lowest ('low'), NOT 'high'
        self.key["run"] = "r-effort-s"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **(self.freeze | dict(nodes={"a": self.card | dict(difficulty="S")})))
        res_s = self.cli("dispatch", **self.write, node="a", action="make", target="out-s",
                         spec=str(self.spec), authorized=True, pools=pools_codex,
                         env_extra={"CONFLUX_POLICY": str(terra_policy)})
        self.assertEqual(res_s["model"], "gpt-6.1-terra")
        self.assertEqual(res_s["effort"], "low")
        # 2. M difficulty with no per-effort data picks 'medium', NOT 'high'
        self.key["run"] = "r-effort-m"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **(self.freeze | dict(nodes={"a": self.card | dict(difficulty="M")})))
        res_m = self.cli("dispatch", **self.write, node="a", action="make", target="out-m",
                         spec=str(self.spec), authorized=True, pools=pools_codex,
                         env_extra={"CONFLUX_POLICY": str(terra_policy)})
        self.assertEqual(res_m["model"], "gpt-6.1-terra")
        self.assertEqual(res_m["effort"], "medium")
        # 3. DSH reproduction: efforts=['off', 'high'] must pick 'off', NOT 'high' via lexicographic tie
        self.key["run"] = "r-dsh-repro"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **(self.freeze | dict(nodes={"a": self.card | dict(role="research", difficulty="M")})))
        pools_dsh = {"x": dict(agent="dsh", available=True, cost=1, seconds=20, poolQualified=True,
                               balance=50, closing=2, expires=4000000000)}
        res_dsh = self.cli("dispatch", **self.write, node="a", action="research", target="out-dsh",
                           spec=str(self.spec), authorized=True, pools=pools_dsh,
                           env_extra={"CONFLUX_POLICY": str(terra_policy)})
        self.assertEqual(res_dsh["agent"], "dsh")
        self.assertEqual(res_dsh["effort"], "off")
        # 4. Explicit candidates tie on M between 'high' and 'low' picks conservative 'low', NOT 'high'
        self.key["run"] = "r-tie-no-high"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        c_hi = self._base_candidate(route=["codex", "m1", "model-a"], effort="high", cost=2, seconds=10)
        c_lo = self._base_candidate(route=["codex", "m1", "model-a"], effort="low", cost=2, seconds=10)
        res_tie = self.cli("dispatch", **self.write, node="a", action="make", target="out-tie",
                           spec=str(self.spec), authorized=True, candidates=[c_hi, c_lo],
                           pools={"x": self._pool()})
        self.assertEqual(res_tie["effort"], "low")
        # 5. Cross-model effort tiers are NOT directly equated: alpha(high) vs codex(low) on equal cost/seconds/free
        self.key["run"] = "r-no-cross-model-equiv"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **(self.freeze | dict(budget={"p_alpha": 100, "p_codex": 100})))
        c_alpha_hi = self._base_candidate(route=["alpha", "m1", "alpha-m1"], pool="p_alpha", channel="c1",
                                          effort="high", cost=2, seconds=10)
        c_codex_lo = self._base_candidate(route=["codex", "m1", "model-a"], pool="p_codex", channel="c2",
                                          effort="low", cost=2, seconds=10)
        res_cross = self.cli("dispatch", **self.write, node="a", action="make", target="out-cm",
                             spec=str(self.spec), authorized=True, candidates=[c_codex_lo, c_alpha_hi],
                             pools={"p_alpha": self._pool(), "p_codex": self._pool()})
        self.assertEqual(res_cross["agent"], "alpha")
        self.assertEqual(res_cross["effort"], "high")

    def test_pool_per_profile_estimates_deadline_and_qualification(self):
        self._prime_catalog(["codex"])
        profiles = [
            {"model": "gpt-6.1-terra", "effort": "low", "cost": 1, "seconds": 45},
            {"model": "gpt-6.1-terra", "effort": "medium", "cost": 2, "seconds": 18},
            {"model": "gpt-6.1-terra", "effort": "high", "cost": 4, "seconds": 8},
        ]
        pools = {"x": dict(agent="codex", available=True, balance=50, closing=2,
                           expires=4000000000, profiles=profiles)}
        # Deadline 25s excludes low (45s), selects medium (cost 2, 18s) over high (cost 4, 8s)
        self.key["run"] = "r-deadline-25"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **(self.freeze | dict(nodes={"a": self.card | dict(deadline=25)})))
        res25 = self.cli("dispatch", **self.write, node="a", action="make", target="out-25",
                         spec=str(self.spec), authorized=True, pools=pools)
        self.assertEqual(res25["model"], "gpt-6.1-terra")
        self.assertEqual(res25["effort"], "medium")
        # Tight deadline 10s excludes low & medium, selects high (8s)
        self.key["run"] = "r-deadline-10"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **(self.freeze | dict(nodes={"a": self.card | dict(deadline=10)})))
        res10 = self.cli("dispatch", **self.write, node="a", action="make", target="out-10",
                         spec=str(self.spec), authorized=True, pools=pools)
        self.assertEqual(res10["effort"], "high")
        # Independent per-effort qualification: disabling high fails closed under deadline=10
        profiles_no_hi = [
            {"model": "gpt-6.1-terra", "effort": "low", "cost": 1, "seconds": 45},
            {"model": "gpt-6.1-terra", "effort": "medium", "cost": 2, "seconds": 18},
            {"model": "gpt-6.1-terra", "effort": "high", "cost": 4, "seconds": 8, "available": False},
        ]
        self.key["run"] = "r-deadline-10-fail"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **(self.freeze | dict(nodes={"a": self.card | dict(deadline=10)})))
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out-10f",
                 spec=str(self.spec), authorized=True,
                 pools={"x": dict(agent="codex", available=True, balance=50, closing=2,
                                  expires=4000000000, profiles=profiles_no_hi)})

    def test_explicit_preference_pressure_override_and_avoid_no_effort_bypass(self):
        self._prime_catalog(["codex", "alpha"])
        prefs_path = self.home / "avoid_bypass_prefs.json"
        prefs_path.write_text(json.dumps({"version": 1, "rules": [
            {"agent": "codex", "model": "model-a", "tier": "avoid"},
            {"agent": "codex", "effort": "low", "tier": "preferred", "priority": 1},
            {"agent": "codex", "model": "gpt-6.1-terra", "effort": "high", "tier": "preferred", "priority": 1},
        ]}), encoding="utf-8")
        # 1. Model-level avoid CANNOT be bypassed by an effort-level preferred rule (switching to 'low')
        self.key["run"] = "r-avoid-no-bypass"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        c_avoid_lo = self._base_candidate(route=["codex", "m1", "model-a"], pool="x", channel="c1",
                                          effort="low", cost=1, seconds=5)
        c_alpha = self._base_candidate(route=["alpha", "m1", "alpha-m1"], pool="y", channel="c2",
                                       effort="low", cost=2, seconds=10)
        res = self.cli("dispatch", **self.write, node="a", action="make", target="out-av",
                       spec=str(self.spec), authorized=True, candidates=[c_avoid_lo, c_alpha],
                       pools={"x": self._pool(), "y": self._pool()},
                       env_extra={"CONFLUX_PREFERENCES": str(prefs_path)})
        self.assertEqual(res["agent"], "alpha")
        # 2. model='default' CANNOT bypass an agent's avoid rule
        self.key["run"] = "r-default-no-avoid-bypass"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        c_def = self._base_candidate(route=["codex", "default", "default"], pool="x", channel="c1",
                                     cost=1, seconds=5)
        c_def.pop("effort")
        c_def.pop("modelVersion")
        res_def = self.cli("dispatch", **self.write, node="a", action="make", target="out-def-av",
                           spec=str(self.spec), authorized=True, candidates=[c_def, c_alpha],
                           pools={"x": self._pool(), "y": self._pool()},
                           env_extra={"CONFLUX_PREFERENCES": str(prefs_path)})
        self.assertEqual(res_def["agent"], "alpha")
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out-def-av2",
                 spec=str(self.spec), authorized=True, allowAvoid=False, candidates=[c_def],
                 pools={"x": self._pool()}, env_extra={"CONFLUX_PREFERENCES": str(prefs_path)})
        # 3. Pools-only: explicit preferred wins on healthy pools, but fast-burning pool pressure overrides it
        now = int(time.time())
        fast_codex = dict(agent="codex", available=True, cost=2, seconds=20,
                          balance=15, closing=2, capacity=100, windowSeconds=18000,
                          resetAt=now + 14400, expires=now + 14400)
        healthy_alpha = dict(agent="alpha", available=True, cost=2, seconds=20,
                             balance=80, closing=2, capacity=100, windowSeconds=18000,
                             resetAt=now + 14400, expires=now + 14400)
        self.key["run"] = "r-pools-pressure-override"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        res_ov = self.cli("dispatch", **self.write, node="a", action="make", target="out-ov",
                          spec=str(self.spec), authorized=True,
                          pools={"x": fast_codex, "y": healthy_alpha},
                          env_extra={"CONFLUX_PREFERENCES": str(prefs_path)})
        self.assertEqual(res_ov["agent"], "alpha")
        self.assertEqual(res_ov["effort"], "low")

    def test_adapter_new_authorized_channel_and_mixed_pool(self):
        self._prime_catalog(["codex", "dsh", "alpha"])
        # 1. New authorized channel 'alpha' works via pools-only (no hardcoded agent allowlist in routing)
        self.key["run"] = "r-new-channel"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        res_alpha = self.cli("dispatch", **self.write, node="a", action="make", target="out-alpha",
                             spec=str(self.spec), authorized=True,
                             pools={"x": dict(agent="alpha", available=True, cost=2, seconds=15,
                                              balance=50, closing=2, expires=4000000000)})
        self.assertEqual(res_alpha["agent"], "alpha")
        self.assertEqual(res_alpha["model"], "alpha-m1")
        self.assertEqual(res_alpha["effort"], "low")
        # 2. Mixed pool: shared pool with codex + dsh profiles
        mixed = {"x": dict(available=True, balance=50, closing=2, expires=4000000000, profiles=[
            {"agent": "codex", "model": "model-a", "effort": "low", "cost": 3, "seconds": 25},
            {"agent": "dsh", "model": "[\"prov\",\"fast\"]", "effort": "off",
             "cost": 1, "seconds": 10, "poolQualified": True},
        ])}
        # On research role: dsh is eligible in mixed pool and wins on lower cost
        self.key["run"] = "r-mixed-research"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **(self.freeze | dict(nodes={"a": self.card | dict(role="research")})))
        res_mr = self.cli("dispatch", **self.write, node="a", action="research", target="out-mr",
                          spec=str(self.spec), authorized=True, pools=mixed)
        self.assertEqual(res_mr["agent"], "dsh")
        self.assertEqual(res_mr["effort"], "off")
        # On make role: default auto-enumeration still only allows dsh research/verify
        # low+read, so codex wins in the same mixed pool (explicit candidates may use dsh).
        self.key["run"] = "r-mixed-make"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **(self.freeze | dict(nodes={"a": self.card | dict(role="make")})))
        res_mm = self.cli("dispatch", **self.write, node="a", action="make", target="out-mm",
                          spec=str(self.spec), authorized=True, pools=mixed)
        self.assertEqual(res_mm["agent"], "codex")
        self.assertEqual(res_mm["effort"], "low")

    def test_trial_failed_launch_keeps_reservation(self):
        from test_dispatch import fake_orca
        self._prime_catalog(["alpha"])
        self.cli("freeze", **self.freeze)
        fake_orca(self.home / "orca", "import sys\nsys.exit(1)\n")
        pools = {"x": dict(agent="alpha", available=True, balance=50, closing=2, expires=4000000000,
                            profiles=[dict(model="alpha-m1", effort="low", cost=1, seconds=10, trial=True)])}
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out",
                 spec=str(self.spec), authorized=True, pools=pools, trialBudget=5.0)
        perf = self.cli("perf")
        self.assertEqual(perf["trial_dispatches"], 1)
        self.assertEqual(perf["trial_spent"], 1.0)
        self.assertEqual(list(perf["trial_models"].values()), [1])

    def test_trial_end_to_end_positive_and_rejections(self):
        from conflux_perf import empty_perf, record_dispatch, save_perf
        from conflux_routing import select
        self._prime_catalog(["codex", "alpha"])
        self.cli("freeze", **self.freeze)
        # Start with no dispatches to verify cold-start does not depend on the global ratio.
        state_root = self.home / ".local/state/conflux/v2"
        perf = empty_perf()
        save_perf(state_root, perf)
        # 1. Positive end-to-end trial dispatch via pools-only authorized experimental profile + trialBudget
        pools = {
            "x": dict(agent="alpha", available=True, balance=50, closing=2, expires=4000000000,
                      profiles=[{"model": "alpha-m1", "effort": "low", "cost": 1, "seconds": 10, "trial": True}]),
            "y": dict(agent="codex", available=True, cost=2, seconds=30,
                      balance=50, closing=2, expires=4000000000),
        }
        res = self.cli("dispatch", **self.write, node="a", action="make", target="out-trial",
                       spec=str(self.spec), authorized=True, pools=pools, trialBudget=5.0)
        self.assertEqual(res["agent"], "alpha")
        self.assertEqual(res["model"], "alpha-m1")
        self.assertEqual(res["effort"], "low")
        self.assertTrue(res["trial"])
        self.assertIn("低风险试用", res["reason"])
        argv = json.loads(self.calls.read_text().splitlines()[-1])
        self.assertEqual(argv[argv.index("--agent") + 1], "alpha")
        self.assertEqual(argv[argv.index("--model") + 1], "alpha-m1")
        self.assertEqual(argv[argv.index("--effort") + 1], "low")
        table = self.cli("progress")
        self.assertIn("低风险试用", table)
        # Receipt + accept records trial sample in perf.json
        self.write.update(version=res["version"])
        rec = self.cli("receipt", **self.write, node="a", attempt=res["attempt"],
                       dispatch=res["dispatch"], message="mt1", result="done",
                       stopped=True, evidence="ok", actual=1)
        self.write.update(version=rec["version"])
        self.cli("accept", **self.write, node="a", state="passed", screen=True,
                 independent=True, review="APPROVE", evidence="ok")
        perf_after = self.cli("perf")
        self.assertEqual(perf_after["total_dispatches"], 1)
        self.assertEqual(perf_after["trial_dispatches"], 1)
        self.assertEqual(perf_after["trial_spent"], 1.0)
        trial_cells = [v for k, v in perf_after["cells"].items() if '"alpha-m1"' in k]
        self.assertEqual(len(trial_cells), 1)
        self.assertEqual(trial_cells[0]["state"], "trial")
        self.assertEqual(trial_cells[0]["samples"], 1)
        # 2. After three cold trials the ratio cap excludes alpha on attempt four.
        self.key["run"] = "r-trial-cap"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        res2 = self.cli("dispatch", **self.write, node="a", action="make", target="out-trial2",
                        spec=str(self.spec), authorized=True, pools=pools, trialBudget=5.0)
        self.assertEqual(res2["agent"], "alpha")
        self.assertTrue(res2["trial"])
        for index, expected_trial in ((3, True), (4, False)):
            self.key["run"] = f"r-trial-{index}"
            self.cli("freeze", **self.freeze)
            result = self.cli("dispatch", **self.write, node="a", action="make", target=f"out-{index}",
                              spec=str(self.spec), authorized=True, pools=pools, trialBudget=5.0)
            self.assertEqual(result["agent"], "alpha" if index == 3 else "codex")
            self.assertEqual(result["trial"], expected_trial)
        self.assertEqual(self.cli("perf")["trial_dispatches"], 3)
        # 3. Trial rejections: ratio > 5%, missing budget, default model, high risk, perf=None
        self.key["run"] = "r-trial-rejects"
        self.write = dict(owner="one", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        # Reset perf to 19 normal so ratio/budget/safety guards are tested independently
        perf2 = empty_perf()
        for _ in range(19):
            record_dispatch(perf2, False, 1.0)
        save_perf(state_root, perf2)
        only_trial_pool = {"x": pools["x"]}
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out-r1",
                 spec=str(self.spec), authorized=True, pools=only_trial_pool,
                 trialBudget=5.0, trialMaxRatio=0.06)
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out-r2",
                 spec=str(self.spec), authorized=True, pools=only_trial_pool)
        c_def_trial = self._base_candidate(route=["codex", "default", "default"], trial=True)
        c_def_trial.pop("effort")
        c_def_trial.pop("modelVersion")
        self.cli("dispatch", True, **self.write, node="a", action="make", target="out-r3",
                 spec=str(self.spec), authorized=True, candidates=[c_def_trial],
                 pools={"x": self._pool()}, trialBudget=5.0)
        # Missing perf (perf=None) MUST NOT bypass trial_allowed!
        state_snap = self.cli("status", private=True)
        q_direct = dict(
            node="a", action="make", target="out-noperf", spec=str(self.spec), authorized=True,
            candidates=[self._base_candidate(route=["alpha", "m1", "alpha-m1"], effort="low", trial=True)],
            pools={"x": self._pool()}, trialBudget=5.0,
        )
        old_env = {k: os.environ.get(k) for k in ("CONFLUX_POLICY", "CONFLUX_CATALOG_CACHE")}
        try:
            os.environ["CONFLUX_POLICY"] = str(self.policy_path)
            os.environ["CONFLUX_CATALOG_CACHE"] = str(self.home / "catalog_cache.json")
            with self.assertRaises(ValueError):
                select(state_snap, q_direct, {}, perf=None)
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
