import json, math, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _cell(samples=0, passed=0, failed=0, rework=0, major=0, state="new"):
    return dict(samples=samples, passed=passed, failed=failed, majorErrors=major,
                reworkCount=rework, totalSeconds=0.0, totalCost=0.0,
                state=state, lastSeen=0, driftCount=0)


class PerfFallbackTests(unittest.TestCase):
    def setUp(self):
        from conflux_perf import empty_perf
        self.perf = empty_perf()

    def put(self, key, **kw):
        self.perf["cells"][key] = _cell(**kw)

    def test_fallback_pools_env_difficulty_and_mode_below_fine_threshold(self):
        from conflux_perf import cell_key, evaluate_cell
        base = ("codex", "model-a", "v1", "high")
        # Fine cells hold 2/2/1 samples: none reaches 5 on its own.
        self.put(cell_key(*base, "local", "code", "make", "M", "chat"), samples=2, passed=2)
        self.put(cell_key(*base, "remote", "code", "make", "S", "terminal"), samples=2, passed=2)
        self.put(cell_key(*base, "local", "code", "make", "L"), samples=1, passed=1)
        # An unseen fine combination pools the compact core (agent/model/version/effort/domain/role).
        candidate = cell_key(*base, "local", "code", "make", "XL", "chat")
        ok, delta, state = evaluate_cell(self.perf, candidate)
        self.assertTrue(ok)
        self.assertEqual(state, "active")
        self.assertEqual(delta, -0.075)  # 5/5 passed, no rework: (0.7-1)*0.25
        # The opt-out switch restores exact-cell-only semantics.
        self.assertEqual(evaluate_cell(self.perf, candidate, fallback=False), (True, 0.0, "new"))

    def test_fallback_requires_five_and_respects_core_isolation(self):
        from conflux_perf import cell_key, evaluate_cell
        key = cell_key("codex", "model-a", "v1", "high", "local", "code", "make", "M")
        self.put(key, samples=4, passed=4)
        self.assertEqual(evaluate_cell(self.perf, key), (True, 0.0, "new"))
        self.put(key, samples=5, passed=5, state="active")
        # Different domain / role / effort / model / agent never pool.
        for other in [
            cell_key("codex", "model-a", "v1", "high", "local", "docs", "make", "M"),
            cell_key("codex", "model-a", "v1", "high", "local", "code", "verify", "M"),
            cell_key("codex", "model-a", "v1", "low", "local", "code", "make", "M"),
            cell_key("codex", "model-b", "v1", "high", "local", "code", "make", "M"),
            cell_key("alpha", "model-a", "v1", "high", "local", "code", "make", "M"),
        ]:
            with self.subTest(key=other):
                self.assertEqual(evaluate_cell(self.perf, other), (True, 0.0, "new"))

    def test_recorded_outcomes_pool_across_difficulty_without_double_counting(self):
        from conflux_perf import cell_key, evaluate_cell, record_outcome
        req = dict(agent="codex", model="model-a", resolvedModel="actual", effort="high", modelVersion="v1")
        for i, difficulty in enumerate(["M", "M", "S", "L", "S"]):
            card = dict(domain="code", role="make", difficulty=difficulty)
            attempt = dict(plan=dict(requested=req), attempt=f"pool-{i}",
                           observed=dict(model="actual", effort="high"))
            self.assertTrue(record_outcome(self.perf, attempt, card, dict(state="passed"), True))
        # Storage stays fine-grained: 3 cells, 5 samples in total, no double count.
        self.assertEqual(len(self.perf["cells"]), 3)
        self.assertEqual(sum(c["samples"] for c in self.perf["cells"].values()), 5)
        key = cell_key("codex", "model-a", "v1", "high", "local", "code", "make", "M")
        self.assertEqual(self.perf["cells"][key]["samples"], 2)
        self.assertEqual(evaluate_cell(self.perf, key), (True, -0.075, "active"))

    def test_same_version_suspension_blocks_siblings_other_version_escapes(self):
        from conflux_perf import cell_key, evaluate_cell
        self.put(cell_key("codex", "model-a", "v1", "high", "remote", "code", "make", "S"),
                 samples=1, failed=1, major=1, state="suspended")
        self.put(cell_key("codex", "model-a", "v1", "high", "local", "code", "make", "M"),
                 samples=4, passed=4)
        candidate = cell_key("codex", "model-a", "v1", "high", "local", "code", "make", "XL")
        self.assertEqual(evaluate_cell(self.perf, candidate), (False, 0.0, "suspended"))
        # A different version is isolated from the suspension (existing semantics).
        other_version = cell_key("codex", "model-a", "v2", "high", "local", "code", "make", "XL")
        self.assertEqual(evaluate_cell(self.perf, other_version), (True, 0.0, "new"))

    def test_cross_version_pooling_only_lends_active_history(self):
        from conflux_perf import cell_key, evaluate_cell
        self.put(cell_key("codex", "model-a", "v1", "high", "local", "code", "make", "M"),
                 samples=5, passed=5, state="active")
        candidate = cell_key("codex", "model-a", "v2", "high", "remote", "code", "make", "S", "terminal")
        self.assertEqual(evaluate_cell(self.perf, candidate), (True, -0.075, "active"))
        # Once that history is suspended it lends nothing to the new version.
        self.perf["cells"][cell_key("codex", "model-a", "v1", "high", "local", "code", "make", "M")].update(
            state="suspended", majorErrors=1)
        self.assertEqual(evaluate_cell(self.perf, candidate), (True, 0.0, "new"))

    def test_reverify_cell_gains_nothing_from_pool_and_keeps_history(self):
        from conflux_perf import cell_key, evaluate_cell, record_outcome
        req = dict(agent="codex", model="model-a", resolvedModel="actual", effort="high", modelVersion="v1")
        for i in range(5):
            attempt = dict(plan=dict(requested=req), attempt=f"base-{i}",
                           observed=dict(model="actual", effort="high"))
            record_outcome(self.perf, attempt, dict(domain="code", role="make", difficulty="M"),
                           dict(state="passed"), True)
        key = cell_key("codex", "model-a", "v1", "high", "local", "code", "make", "M")
        # Runtime drift (requested effort changed to low, observed stays high)
        # marks reverify without clearing history.
        attempt = dict(plan=dict(requested=dict(req, effort="low")), attempt="drift-1",
                       observed=dict(model="actual", effort="high"))
        record_outcome(self.perf, attempt, dict(domain="code", role="make", difficulty="M"),
                       dict(result="done"))
        record_outcome(self.perf, attempt, dict(domain="code", role="make", difficulty="M"),
                       dict(state="passed"), True)
        cell = self.perf["cells"][key]
        self.assertEqual((cell["state"], cell["samples"], cell["driftCount"]), ("reverify", 5, 1))
        self.assertEqual(evaluate_cell(self.perf, key), (True, 0.0, "reverify"))
        # A drifted sibling inside the pool also suppresses any pooled bonus.
        self.put(cell_key("codex", "model-a", "v1", "high", "remote", "code", "make", "S"),
                 samples=5, passed=5, state="reverify")
        sibling_candidate = cell_key("codex", "model-a", "v1", "high", "local", "code", "make", "XL")
        self.assertEqual(evaluate_cell(self.perf, sibling_candidate), (True, 0.0, "new"))

    def test_major_error_suspension_and_clean_sample_unblock_unchanged(self):
        from conflux_perf import record_outcome
        card = dict(domain="code", role="make", difficulty="M")
        def attempt(alias, n):
            return dict(attempt=n, observed=dict(agent="alpha", model="real"),
                        plan=dict(requested=dict(agent="alpha", model=alias, resolvedModel="real", modelVersion="v")))
        record_outcome(self.perf, attempt("a", "1"), card, dict(state="passed"), True)
        record_outcome(self.perf, attempt("b", "2"), card, dict(majorError=True))
        cell = next(iter(self.perf["cells"].values()))
        self.assertEqual(cell["state"], "suspended")
        record_outcome(self.perf, attempt("b", "3"), card, dict(state="passed"), True)
        self.assertEqual((cell["state"], cell["majorErrors"], cell["samples"]), ("reverify", 0, 3))


class CostCalibrationUnitTests(unittest.TestCase):
    def test_calibration_clamps_to_guardrail_band(self):
        from conflux_routing import calibrate_cost_weight
        # Median ignores the peak; desired 0.5 clamps up to 0.5 * static(4) = 2.
        self.assertEqual(calibrate_cost_weight(4, [1, 1, 1, 1, 1000], 2), (2.0, "calibrated"))
        # Desired 50 clamps down to 2.0 * static(4) = 8.
        self.assertEqual(calibrate_cost_weight(4, [100] * 5, 2), (8.0, "calibrated"))
        # Inside the band the median-implied weight is used verbatim.
        self.assertEqual(calibrate_cost_weight(2, [30] * 5, 10), (3.0, "calibrated"))

    def test_calibration_falls_back_to_static_without_enough_valid_data(self):
        from conflux_routing import calibrate_cost_weight
        junk = [0, -3, "x", None, True, math.inf, math.nan]
        self.assertEqual(calibrate_cost_weight(4, [1] * 4 + junk, 2), (4, "static"))
        self.assertEqual(calibrate_cost_weight(4, [1] * 5, 2, enabled=False), (4, "static"))
        self.assertEqual(calibrate_cost_weight(4, [1] * 5, 0), (4, "static"))
        self.assertEqual(calibrate_cost_weight(4, [1] * 5, None), (4, "static"))
        self.assertEqual(calibrate_cost_weight(4, None, 2), (4, "static"))
        for bad_static in (0, -2, "4", None, True):
            with self.subTest(static=bad_static):
                self.assertEqual(calibrate_cost_weight(bad_static, [1] * 5, 2), (bad_static, "static"))

    def test_measured_samples_match_agent_model_channel_and_skip_damage(self):
        from conflux_routing import measured_cost_samples
        rows = [
            dict(agent="codex", model="model-a", channel="c1", measuredCost=3),
            dict(agent="codex", model="model-a", channel="c1", cost=5),
            dict(agent="codex", resolvedModel="actual", channel="c1", actual=7),
            dict(agent="codex", model="model-a", cost=11),  # legacy row without channel
            dict(agent="codex", model="model-a", channel="c2", cost=13),  # wrong channel
            dict(agent="alpha", model="model-a", channel="c1", cost=17),  # wrong agent
            dict(agent="codex", model="model-b", channel="c1", cost=19),  # wrong model
            dict(agent="codex", model="model-a", channel="c1", cost=-23),
            dict(agent="codex", model="model-a", channel="c1", cost="bad"),
            "not-a-row",
        ]
        got = measured_cost_samples(rows, agent="codex", model=("model-a", "actual"), channel="c1")
        self.assertEqual(got, [3.0, 5.0, 7.0, 11.0])

    def test_measured_samples_filter_mismatched_units(self):
        from conflux_routing import calibrate_cost_weight, measured_cost_samples
        rows = [
            dict(agent="codex", model="model-a", channel="c1", cost=3, unit="credits"),
            dict(agent="codex", model="model-a", channel="c1", cost=5, currency="credits"),
            dict(agent="codex", model="model-a", channel="c1", cost=7),  # legacy: no unit
            dict(agent="codex", model="model-a", channel="c1", cost=100, unit="USD"),
            dict(agent="codex", model="model-a", channel="c1", cost=100, currency="CNY"),
            dict(agent="codex", model="model-a", channel="c1", cost=100, unit="credits", currency="USD"),
        ]
        got = measured_cost_samples(rows, agent="codex", model="model-a", channel="c1", unit="credits")
        self.assertEqual(got, [3.0, 5.0, 7.0])
        # Filtered mismatched samples cannot reach the >=5 calibration floor.
        self.assertEqual(calibrate_cost_weight(4, got, 2), (4, "static"))

    def test_lenient_ledger_loading(self):
        from conflux_usage import load_ledger_rows
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "ledger.jsonl"
            self.assertEqual(load_ledger_rows(path), [])
            self.assertEqual(load_ledger_rows(None), [])
            good = [dict(ts="2026-11-26T10:00:00Z", dispatch_id="d1", agent="codex"),
                    dict(ts="2026-11-26T10:00:00Z", dispatch_id="d2", agent="alpha")]
            path.write_text("".join(json.dumps(r) + "\n" for r in good) + "{bad json\n\n[1, 2]\n", encoding="utf-8")
            import io
            from contextlib import redirect_stderr
            with redirect_stderr(io.StringIO()):
                self.assertEqual(load_ledger_rows(path), good)


class RoutingCostCalibrationTests(unittest.TestCase):
    def setUp(self):
        os.environ.pop("ORCA_AGENT_SESSION_ID", None)
        os.environ.pop("CONFLUX_COORD_HANDLE", None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.key = dict(project="ps1b", task="t", run="r1")
        self.write = dict(owner="coord1", epoch=1, version=1)
        self.card = dict(goal="g", inputs="v1", output="o", evidence="e", risk="low",
                         permission="read", deps=[], role="make", domain="code", difficulty="M")
        self.freeze = dict(owner="coord1", confirmed=True, contract="secret-s1b",
                           nodes={"a": self.card}, next="verify", title="demo",
                           budget={"x": 100, "y": 100}, decisions=["keep baseline"])
        self.policy_path = self.home / "policy.json"
        self.policy_path.write_text(json.dumps({"routes": [
            dict(agent="codex", profile="m1", model="model-a", billing="subscription", keep_open_default=False),
            dict(agent="alpha", profile="m1", model="alpha-m1", billing="subscription", keep_open_default=False),
        ]}))
        self.spec = self.home / "spec.md"
        self.spec.write_text("s1b task")
        self.ledger = self.home / "ledger.jsonl"
        self._install_fake_orca()
        self._prime_catalog()

    def _install_fake_orca(self):
        from test_dispatch import fake_orca
        fake_orca(self.home / "orca", """import sys, json, pathlib
root = pathlib.Path(__file__).parent
if sys.argv[1:3] == ['agent', 'models']:
    agent = sys.argv[sys.argv.index('--agent') + 1]
    catalogs = {
        'codex': [{'id': 'model-a', 'efforts': [{'value': 'low'}, {'value': 'high'}]}],
        'alpha': [{'id': 'alpha-m1', 'efforts': [{'value': 'low'}, {'value': 'high'}]}],
    }
    print(json.dumps({'ok': True, 'result': {
        'agent': agent, 'origin': 'probe', 'fetchedAt': 1797052357707,
        'models': catalogs.get(agent, [])}}))
    sys.exit(0)
p = root / 'calls'
with p.open('a') as f:
    print(json.dumps(sys.argv[1:]),file=f)
n = len(p.read_text().splitlines())
out = {'result': {'dispatchId': f'disp{n}', 'runtimeMode': 'chat'}}
if '--model' in sys.argv:
    out['result']['resolvedModel'] = sys.argv[sys.argv.index('--model') + 1]
print(json.dumps(out))
""")

    def _env(self, extra=None):
        e = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                 PATH=str(self.home) + os.pathsep + os.environ["PATH"],
                 CONFLUX_POLICY=str(self.policy_path),
                 CONFLUX_LEDGER=str(self.ledger))
        e.pop("CONFLUX_ROUTING", None)
        e.pop("CONFLUX_PREFERENCES", None)
        e.pop("CONFLUX_COST_CALIBRATE", None)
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
                           cwd=str(ROOT), env=self._env(env_extra))
        self.assertEqual(p.returncode, 2 if bad else 0, p.stderr)
        return p.stdout if (op in ("progress", "handoff") or bad) else json.loads(p.stdout)

    def _prime_catalog(self):
        return self.cli("catalog", agents=["codex", "alpha"])

    def _cand(self, **over):
        c = dict(route=["codex", "m1", "model-a"], pool="x", channel="c1", available=True,
                 allowed=True, local=True, tools=[], ability=["make", "code", "M"],
                 permissions=["read"], risks=["low"], cost=2, seconds=10, quality=5,
                 effort="low", environment="local", mode="chat", modelVersion="v1")
        c.update(over)
        return c

    def _pool(self, **over):
        now = int(time.time())
        p = dict(balance=50, closing=2, capacity=100, windowSeconds=18000,
                 resetAt=now + 14400, expires=now + 14400, unit="credits")
        p.update(over)
        return p

    def _ledger_rows(self, costs):
        rows = [dict(ts="2026-11-26T10:00:00Z", dispatch_id=f"s{i}", agent="codex",
                     model="model-a", channel="c1", measuredCost=c) for i, c in enumerate(costs)]
        self.ledger.write_text("".join(json.dumps(r) + "\n" for r in rows) + "{damaged\n", encoding="utf-8")

    def _dispatch_weighted(self, **q_extra):
        self.cli("freeze", **self.freeze)
        pool = self._pool(profiles=[dict(agent="codex", model="model-a", costWeight=4)])
        return self.cli("dispatch", **self.write, node="a", action="make", target="out",
                        spec=str(self.spec), authorized=True, candidates=[self._cand()],
                        pools={"x": pool}, **q_extra)

    def test_enabled_calibration_clamps_low_and_exposes_source(self):
        self._ledger_rows([1] * 5)  # median 1 / cost 2 -> desired 0.5, clamped to 0.5*static(4)=2
        result = self._dispatch_weighted(costCalibrate=True)
        self.assertEqual(result["costs"]["exec"], 4)
        self.assertEqual(result["credibility"]["costWeightSource"], "calibrated")

    def test_enabled_calibration_clamps_high(self):
        self._ledger_rows([100] * 5)  # desired 50, clamped to 2.0*static(4)=8 -> exec 16
        result = self._dispatch_weighted(costCalibrate=True)
        self.assertEqual(result["costs"]["exec"], 16)
        self.assertEqual(result["credibility"]["costWeightSource"], "calibrated")

    def test_disabled_calibration_keeps_static_weight(self):
        self._ledger_rows([1] * 5)
        result = self._dispatch_weighted()
        self.assertEqual(result["costs"]["exec"], 8)
        self.assertEqual(result["credibility"]["costWeightSource"], "static")

    def test_insufficient_or_damaged_samples_fall_back_to_static(self):
        # Only 3 valid samples; the rest are damaged or invalid values.
        rows = [dict(ts="2026-11-26T10:00:00Z", dispatch_id=f"s{i}", agent="codex",
                     model="model-a", channel="c1", measuredCost=c)
                for i, c in enumerate([1, 1, 1, -9, "bad"])]
        self.ledger.write_text("".join(json.dumps(r) + "\n" for r in rows) + "{damaged\n", encoding="utf-8")
        result = self._dispatch_weighted(costCalibrate=True)
        self.assertEqual(result["costs"]["exec"], 8)
        self.assertEqual(result["credibility"]["costWeightSource"], "static")


if __name__ == "__main__":
    unittest.main()
