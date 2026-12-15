import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class V22Tests(unittest.TestCase):
    def setUp(self):
        os.environ.pop("ORCA_AGENT_SESSION_ID", None)
        os.environ.pop("CONFLUX_COORD_HANDLE", None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.key = dict(project="p22", task="t22", run="r1")
        self.write = dict(owner="coord1", epoch=1, version=1)
        self.card = dict(
            goal="g", inputs="v1", output="o", evidence="e", risk="low",
            permission="read", deps=[], role="make", domain="code", difficulty="M",
        )
        self.freeze = dict(
            owner="coord1", confirmed=True, contract="secret-v22",
            nodes={"a": self.card}, next="verify", title="demo22",
            budget={"p1": 100, "p2": 100, "x": 100, "y": 100},
            decisions=["keep v2.1 baseline"],
        )
        self.policy_path = self.home / "policy.json"
        self.policy_path.write_text(json.dumps({"routes": [
            {"agent": "codex", "profile": "m1", "model": "model-a", "billing": "subscription", "keep_open_default": False},
            {"agent": "alpha", "profile": "m1", "model": "alpha-m1", "billing": "subscription", "keep_open_default": False},
            {"agent": "claude", "profile": "default", "model": "claude-m1", "billing": "paid", "keep_open_default": False},
        ]}), encoding="utf-8")
        self.spec = self.home / "spec.md"
        self.spec.write_text("v2.2 task spec", encoding="utf-8")
        (self.home / "preferences.json").write_text(json.dumps({"version": 1, "rules": []}), encoding="utf-8")
        self.calls = self.home / "calls"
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
        'claude': [{'id': 'claude-m1', 'efforts': [{'value': 'medium'}]}],
    }
    print(json.dumps({'ok': True, 'result': {
        'agent': agent, 'origin': 'probe', 'fetchedAt': 1797052357707,
        'models': catalogs.get(agent, [])}}))
    sys.exit(0)
p = root / 'calls'
with p.open('a') as f:
    print(json.dumps(sys.argv[1:]), file=f)
n = len(p.read_text().splitlines())
out = {'result': {'dispatchId': f'disp{n}', 'runtimeMode': 'chat'}}
if '--model' in sys.argv:
    out['result']['resolvedModel'] = sys.argv[sys.argv.index('--model') + 1]
if '--effort' in sys.argv:
    out['result']['effort'] = sys.argv[sys.argv.index('--effort') + 1]
print(json.dumps(out))
""")

    def _env(self, extra=None):
        e = dict(
            os.environ,
            HOME=str(self.home),
            USERPROFILE=str(self.home),
            PATH=str(self.home) + os.pathsep + os.environ["PATH"],
            CONFLUX_POLICY=str(self.policy_path),
            CONFLUX_LEDGER=str(self.home / "ledger.jsonl"),
            CONFLUX_CATALOG_CACHE=str(self.home / "catalog_cache.json"),
            CONFLUX_PREFERENCES=str(self.home / "preferences.json"),
        )
        if extra:
            e.update(extra)
        return e

    def cli(self, op, bad=False, env_extra=None, use_wrapper=False, **kw):
        if op == "freeze" and not bad and "qualifications" not in kw and "protocol" not in kw:
            from test_v2 import seed_legacy
            seed_legacy(self, **kw)
            op, kw = "status", {"run": kw.get("run", self.key["run"])}
        entry = [str(ROOT / "bin" / ("conflux.cmd" if os.name == "nt" else "conflux"))] if use_wrapper else [sys.executable, str(ROOT / "conflux.py")]
        p = subprocess.run(
            [*entry, "v2", op],
            input=json.dumps(self.key | kw),
            text=True,
            capture_output=True,
            encoding="utf-8",
            env=self._env(env_extra),
        )
        self.assertEqual(p.returncode, 2 if bad else 0, p.stderr)
        return p.stdout if op in ("progress", "handoff") or bad else json.loads(p.stdout)

    def _prime_catalog(self):
        self.cli("catalog", agents=["codex", "alpha", "claude"])

    def _cand(self, **over):
        c = dict(
            route=["codex", "m1", "model-a"], pool="p1", channel="c1",
            available=True, allowed=True, local=True, tools=[],
            ability=["make", "code", "M"], permissions=["read"], risks=["low"],
            cost=2, seconds=10, quality=5, effort="low",
            environment="local", mode="chat", modelVersion="v1",
        )
        c.update(over)
        return c

    def _pool(self, **over):
        now = int(time.time())
        p = dict(
            balance=50, closing=2, capacity=100, windowSeconds=18000,
            resetAt=now + 14400, expires=now + 14400, unit="credits",
        )
        p.update(over)
        return p

    def test_check_reuse_invalidates(self):
        from unittest.mock import patch
        import conflux_check as runner
        with patch.object(runner.Path, "cwd", return_value=self.home), patch.object(runner.subprocess, "run") as call:
            call.return_value.returncode = 0
            call.return_value.stdout = b"Ran 5 tests in 1s"
            evidence = runner.check("tests","deps1")
            self.assertTrue(runner.check("tests","deps1",evidence)["reused"])
            self.assertFalse(runner.check("tests","deps2",evidence)["reused"])
            self.assertFalse(runner.check("tests","deps1",dict(evidence,time=0))["reused"])
            with patch.dict(os.environ, {"PYTHONPATH":"new"}):
                self.assertFalse(runner.check("tests","deps1",evidence)["reused"])
            self.spec.write_text("changed")
            self.assertFalse(runner.check("tests","deps1",evidence)["reused"])

    def test_managed_eight_step_replay(self):
        self._prime_catalog()
        roles = ["make","verify","review","make","verify","review","verify","review"]
        cards = {str(i): dict(self.card, role=r) for i,r in enumerate(roles)}
        options = [self._cand(ability=[r,"code","M"], independent=True, **opts)
                   for r in sorted(set(roles)) for opts in
                   ({}, dict(route=["alpha","m1","alpha-m1"], pool="y", channel="c2"))]
        freeze = dict(self.freeze, nodes=cards, qualifications=options,
                      coordPool="p1", budget={"p1":100,"y":100})
        self.cli("freeze", **freeze)
        pools = {"p1":self._pool(), "y":self._pool()}
        version = 1
        for i,r in enumerate(roles):
            q = dict(self.write, version=version, node=str(i), action="check", target="x"+str(i),
                     authorized=True, spec=str(self.spec), pools=pools, candidates=options[:1])
            if r=="verify":
                from conflux_check import check
                self.assertTrue(check("diff")["ok"])
                continue
            result = self.cli("dispatch", **q)
            self.assertEqual(result["selection"]["count"], 2)
            self.assertEqual(result["agent"], "alpha")
            version = self.cli("receipt", **dict(self.write, version=result["version"]),
                               node=str(i), dispatch=result["dispatch"], attempt=result["attempt"],
                               message="m"+str(i), result="done", stopped=True,
                               actual=2, evidence="ok")["version"]
        self.key["run"]="second"
        self.cli("freeze", True, **freeze)
        self.cli("freeze", True, **dict(freeze, budget={"y":200}), parentRun="r1", parentVersion=version)
        self.cli("freeze", **freeze, parentRun="r1", parentVersion=version)
        self.assertIn("alpha", self.cli("progress"))

    def test_static_model_weights(self):
        self.cli("freeze", **self.freeze)
        candidates = [self._cand(route=[agent, "m1", model], pool="x", channel=agent, cost=2)
                      for agent, model in [("codex", "model-a"), ("alpha", "alpha-m1")]]
        profiles = [dict(agent="codex", model="model-a", costWeight=4),
                    dict(agent="alpha", model="alpha-m1", costWeight=2)]
        result = self.cli("dispatch", **self.write, node="a", action="make", target="out",
                          spec=str(self.spec), authorized=True, candidates=candidates,
                          pools={"x": self._pool(profiles=profiles)})
        self.assertEqual(result["agent"], "alpha")
        self.assertEqual(result["costs"]["exec"], 4)

    def test_cross_pool_shared_pool_soft_preference_and_same_pool_advantage(self):
        # 1. Cross-pool soft preference avoids coordinator's actual sharedPool when costs are equal
        now = int(time.time())
        healthy_shared_a = self._pool(sharedPool="team-a", balance=90)
        healthy_shared_b = self._pool(sharedPool="team-b", balance=90)
        self.cli("freeze", **(self.freeze | dict(coordPool="p1")))
        c_same = self._cand(route=["codex", "m1", "model-a"], pool="p2", channel="c1", cost=2, coordCost=1, seconds=10)
        c_cross = self._cand(route=["alpha", "m1", "alpha-m1"], pool="y", channel="c2", cost=2, coordCost=1, seconds=10)
        res = self.cli(
            "dispatch", **self.write, node="a", action="make", target="out1",
            spec=str(self.spec), authorized=True, candidates=[c_same, c_cross],
            pools={"p1": healthy_shared_a, "p2": healthy_shared_a, "y": healthy_shared_b},
        )
        self.assertEqual(res["agent"], "alpha")
        self.assertEqual(res["costs"], dict(coord=1, exec=2, total=3))

        # 2. Clear advantage stays in the same actual shared pool (soft preference, NOT hard lock)
        self.key["run"] = "r-same-adv"
        self.write = dict(owner="coord1", epoch=1, version=1)
        self.cli("freeze", **(self.freeze | dict(coordPool="p1")))
        c_same_fast = self._cand(
            route=["codex", "m1", "model-a"], pool="p2", channel="c1",
            cost=1, coordCost=0.5, cacheReuseCredit=0.5, seconds=5,
        )
        c_cross_expensive = self._cand(
            route=["alpha", "m1", "alpha-m1"], pool="y", channel="c2",
            cost=25, coordCost=5, seconds=40,
        )
        res2 = self.cli(
            "dispatch", **self.write, node="a", action="make", target="out2", coordPool="p1",
            spec=str(self.spec), authorized=True, candidates=[c_same_fast, c_cross_expensive],
            pools={"p1": healthy_shared_a, "p2": healthy_shared_a, "y": healthy_shared_b},
        )
        self.assertEqual(res2["agent"], "codex")
        self.assertIn("同池避让", res2["reason"])

        # 3. Shared pool holds propagate across pool keys sharing the same sharedPool
        self.key["run"] = "r-shared-hold"
        self.write = dict(owner="coord1", epoch=1, version=1)
        self.cli("freeze", **(self.freeze | dict(nodes={"a": self.card, "b": self.card})))
        shared_tight = dict(sharedPool="team-tight", balance=10, closing=2, expires=now + 3600)
        c_p1 = self._cand(route=["codex", "m1", "model-a"], pool="p1", channel="c1", cost=5, seconds=10)
        c_p2 = self._cand(route=["alpha", "m1", "alpha-m1"], pool="p2", channel="c2", cost=5, seconds=10)
        d1 = self.cli(
            "dispatch", **self.write, node="a", action="make-a", target="out-a",
            spec=str(self.spec), authorized=True, candidates=[c_p1],
            pools={"p1": shared_tight, "p2": shared_tight},
        )
        self.write.update(version=d1["version"])
        # Free on team-tight is now 10 - 2 - 5 = 3 < 5, so dispatching p2 on same sharedPool fails!
        self.cli(
            "dispatch", True, **self.write, node="b", action="make-b", target="out-b",
            spec=str(self.spec), authorized=True, candidates=[c_p2],
            pools={"p1": shared_tight, "p2": shared_tight},
        )

    def test_missing_untrusted_and_unit_mismatch_data_conservative_without_deadlock(self):
        now = int(time.time())
        self.cli("freeze", **(self.freeze | dict(coordPool="p1")))
        healthy = self._pool(balance=80)
        unknown_pool = dict(balance=80, closing=2, expires=now + 3600)
        mismatch_pool = dict(
            balance=80, closing=2, expires=now + 3600,
            unit="USD", burnUnit="tokens/h", burnRate=9999, coordBurnRate=9999,
        )
        untrusted_pool = dict(
            balance=80, closing=2, expires=now + 3600,
            unit="USD", burnUnit="USD", burnRate=9999, coordBurnRate=9999, burnTrusted=False,
        )
        # 1. Healthy known pool beats unknown-trend pool on equal cost
        c_unk = self._cand(route=["codex", "m1", "model-a"], pool="x", channel="c1", cost=2, seconds=10)
        c_hlth = self._cand(route=["alpha", "m1", "alpha-m1"], pool="y", channel="c2", cost=2, seconds=10)
        res = self.cli(
            "dispatch", **self.write, node="a", action="make", target="out1",
            spec=str(self.spec), authorized=True, candidates=[c_unk, c_hlth],
            pools={"x": unknown_pool, "y": healthy},
        )
        self.assertEqual(res["agent"], "alpha")

        # 2. Unknown, unit-mismatched, or untrusted pools do NOT fabricate burn/reserve or deadlock when sole option
        for idx, pool_cfg in enumerate((unknown_pool, mismatch_pool, untrusted_pool), 1):
            with self.subTest(case=idx):
                self.key["run"] = f"r-nodeadlock-{idx}"
                self.write = dict(owner="coord1", epoch=1, version=1)
                self.cli("freeze", **(self.freeze | dict(coordPool="p1")))
                c_only = self._cand(route=["codex", "m1", "model-a"], pool="x", channel="c1", cost=2, seconds=10)
                ok = self.cli(
                    "dispatch", **self.write, node="a", action="make", target=f"out-{idx}",
                    spec=str(self.spec), authorized=True, candidates=[c_only],
                    pools={"x": pool_cfg | dict(sharedPoolUnknown=True)},
                )
                self.assertEqual(ok["agent"], "codex")
                self.assertEqual(ok["credibility"]["overall"], "缺实测")

        # 3. Progress never fabricates missing actual/coordActual/execActual
        table = self.cli("progress")
        self.assertIn("协调成本", table)
        self.assertIn("执行成本", table)
        self.assertIn("可信度", table)
        self.assertIn("缺实测", table)
        self.assertNotIn("实测 2", table)

    def test_duplicate_reserves_and_dynamic_coord_reserve_dedup(self):
        now = int(time.time())
        nodes = {
            "coord": self.card | dict(role="coordinate"),
            "a": self.card,
            "b": self.card,
        }
        self.cli("freeze", **(self.freeze | dict(nodes=nodes)))
        # Hold an active coordinate attempt (reserve=2) on pool x
        coord_disp = self.cli(
            "dispatch", **self.write, node="coord", action="coord-act", target="coord-t",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="x", ability=["coordinate", "code", "M"], cost=2, seconds=5)],
            pools={"x": self._pool(balance=20, closing=2)},
        )
        self.write.update(version=coord_disp["version"])
        # Pool x has balance=10, closing=2, reserves={coordinate:2, review:1, recovery:1, closing:2},
        # duplicate coordReserves entries with same id="c1", and coordPerWork=2 with 1 remaining node ("b").
        # Held = 2 (active coord). coord_target = max(static=2, dynamic=max(2*1, 2))=2.
        # coord_already_held = 2 -> coord_need = 0!
        # sub_need = 0 (coord) + 1 (review) + 1 (recovery) = 2; static_need = max(2, 2, 2) = 2.
        # free = 10 - 2 (static_need) - 2 (held) = 6!
        # Without dedup, it would reserve 2+2+2+2+1+1+2+2 = 14 > 10 and fail!
        dedup_pool = dict(
            balance=10, closing=2, expires=now + 3600, unit="credits",
            reserves={"coordinate": 2, "review": 1, "recovery": 1, "closing": 2},
            coordPerWork=2,
            coordReserves=[{"id": "c1", "amount": 2}, {"id": "c1", "amount": 2}],
        )
        res = self.cli(
            "dispatch", **self.write, node="a", action="make-a", target="out-a",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="x", cost=5, coordCost=1, seconds=10)],
            pools={"x": dedup_pool},
        )
        self.assertEqual(res["agent"], "codex")
        self.assertEqual(res["costs"], dict(coord=1, exec=5, total=6))

    def test_stage_budget_risk_verification_invalidation_handoff_and_real_entry(self):
        # End-to-end via real bin/conflux wrapper entry!
        nodes = {
            "a": self.card | dict(role="make", stage="impl", scope=["mod_a"], risk="low", deadline=12),
            "b": self.card | dict(role="verify", stage="qa", scope=["mod_b"], risk="medium", deps=["a"]),
            "u": self.card | dict(role="verify", stage="qa", scope=["mod_u"], risk="low"),
            "h": self.card | dict(role="review", stage="audit", scope=["mod_a"], risk="high", deps=[]),
        }
        freeze_req = self.freeze | dict(
            nodes=nodes,
            stageBudgets={"impl": {"p1": 5}, "qa": 10, "audit": 10},
            coordPool="p2",
        )
        self.cli("freeze", use_wrapper=True, **freeze_req)

        # 1. Stage budget enforced in BOTH dispatch and intent (cannot exceed impl=5)
        self.cli(
            "dispatch", True, use_wrapper=True, **self.write, node="a", action="make-a", target="t-a",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p1", cost=6, seconds=10)],
            pools={"p1": self._pool(), "p2": self._pool()},
        )
        self.cli(
            "intent", True, use_wrapper=True, **self.write, node="a", action="make-a", attempt="att-bad",
            target="t-a", pool="p1", reserve=6, balance=50, closing=2, expires=4000000000, authorized=True,
        )

        # 2. Deadline includes coordSeconds (10+5=15 > 12 fails; 10+1=11 <= 12 succeeds)
        self.cli(
            "dispatch", True, use_wrapper=True, **self.write, node="a", action="make-a", target="t-a",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p1", cost=3, coordCost=1, seconds=10, coordSeconds=5)],
            pools={"p1": self._pool(), "p2": self._pool()},
        )
        d_a = self.cli(
            "dispatch", use_wrapper=True, **self.write, node="a", action="make-a", target="t-a",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p1", cost=3, coordCost=1, seconds=10, coordSeconds=1)],
            pools={"p1": self._pool(), "p2": self._pool()},
        )
        self.write.update(version=d_a["version"])
        self.assertEqual(d_a["costs"], dict(coord=1, exec=3, total=4))

        # Receipt with split coordActual + execActual; mismatching total actual is rejected!
        self.cli(
            "receipt", True, use_wrapper=True, **self.write, node="a", attempt=d_a["attempt"],
            dispatch=d_a["dispatch"], message="m-bad", result="done", stopped=True,
            evidence="ok", coordActual=1, execActual=3, actual=5,
        )
        rec_a = self.cli(
            "receipt", use_wrapper=True, **self.write, node="a", attempt=d_a["attempt"],
            dispatch=d_a["dispatch"], message="m-a", result="done", stopped=True,
            evidence="ok", coordActual=1, execActual=3, executor="codex-w1",
        )
        self.write.update(version=rec_a["version"])
        table = self.cli("progress", use_wrapper=True)
        self.assertIn("实测 1", table)
        self.assertIn("实测 3", table)
        self.assertIn("实测累计: 协调 1 / 执行 3 / 总 4", table)

        # Independent review node h runs first and sources every accept below.
        d_h = self.cli(
            "dispatch", use_wrapper=True, **self.write, node="h", action="rev-h", target="t-h",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p1", ability=["review", "code", "M"], risks=["high"], independent=True, cost=2, seconds=5)],
            pools={"p1": self._pool(), "p2": self._pool()},
        )
        self.write.update(version=d_h["version"])
        rec_h = self.cli(
            "receipt", use_wrapper=True, **self.write, node="h", attempt=d_h["attempt"],
            dispatch=d_h["dispatch"], message="m-h", result="done", stopped=True,
            evidence="VERDICT: APPROVE ok-h", actual=2,
        )
        self.write.update(version=rec_h["version"])

        # Low-risk a accepts incremental=True
        acc_a = self.cli(
            "accept", use_wrapper=True, **self.write, node="a", state="passed",
            screen=True, independent=True, review="APPROVE", evidence="ok-a", incremental=True,
        )
        self.write.update(version=acc_a["version"])

        # Pass unrelated low-risk node u
        d_u = self.cli(
            "dispatch", use_wrapper=True, **self.write, node="u", action="ver-u", target="t-u",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p1", ability=["verify", "code", "M"], cost=2, seconds=5)],
            pools={"p1": self._pool(), "p2": self._pool()},
        )
        self.write.update(version=d_u["version"])
        rec_u = self.cli(
            "receipt", use_wrapper=True, **self.write, node="u", attempt=d_u["attempt"],
            dispatch=d_u["dispatch"], message="m-u", result="done", stopped=True, evidence="ok-u", actual=2,
        )
        self.write.update(version=rec_u["version"])
        acc_u = self.cli(
            "accept", use_wrapper=True, **self.write, node="u", state="passed",
            screen=True, independent=True, review="APPROVE", evidence="ok-u", incremental=True,
        )
        self.write.update(version=acc_u["version"])

        # Dispatch & pass b (medium), then test invalidation via changedScope without hurting u!
        d_b = self.cli(
            "dispatch", use_wrapper=True, **self.write, node="b", action="ver-b", target="t-b",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p1", ability=["verify", "code", "M"], risks=["medium"], cost=2, seconds=5)],
            pools={"p1": self._pool(), "p2": self._pool()},
        )
        self.write.update(version=d_b["version"])
        rec_b = self.cli(
            "receipt", use_wrapper=True, **self.write, node="b", attempt=d_b["attempt"],
            dispatch=d_b["dispatch"], message="m-b", result="done", stopped=True, evidence="ok-b", actual=2,
        )
        self.write.update(version=rec_b["version"])
        # Medium-risk b rejects incremental without covered scope, passes with explicit scope
        self.cli(
            "accept", True, use_wrapper=True, **self.write, node="b", state="passed",
            screen=True, independent=True, review="APPROVE", evidence="ok-b", incremental=True,
        )
        acc_b = self.cli(
            "accept", use_wrapper=True, **self.write, node="b", state="passed",
            screen=True, independent=True, review="APPROVE", evidence="ok-b",
            incremental=True, scope=["mod_b"],
        )
        self.write.update(version=acc_b["version"])

        # Review node h was already dispatched and receipted with APPROVE above.

        # High-risk h CANNOT pass with incremental=True unless fullVerified=True!
        self.cli(
            "accept", True, use_wrapper=True, **self.write, node="h", state="passed",
            screen=True, independent=True, review="APPROVE", evidence="inc-only", incremental=True,
        )
        acc_h = self.cli(
            "accept", use_wrapper=True, **self.write, node="h", state="passed",
            screen=True, independent=True, review="APPROVE", evidence="full-h", incremental=True, fullVerified=True,
        )
        self.write.update(version=acc_h["version"])

        # High-risk handoff blocks if pending feedback exists, succeeds once resolved and returns 6 lines!
        fb = self.cli(
            "feedback", use_wrapper=True, **self.write, node="h", draft=acc_h["version"],
            reason="check-risk", impact="minor", state="pending",
        )
        self.write.update(version=fb["version"])
        self.cli("handoff", True, use_wrapper=True, node="h")
        fb2 = self.cli(
            "feedback", use_wrapper=True, **self.write, node="h", draft=fb["version"],
            reason="check-risk", impact="minor", state="accepted",
        )
        self.write.update(version=fb2["version"])
        ho_text = self.cli("handoff", use_wrapper=True, node="h")
        self.assertEqual(len(ho_text.splitlines()), 6)

        # Publish & verify 6-line handoff via real wrapper CLI
        ho_dir = self.home / "handoffs"
        ho_dir.mkdir()
        ho_file = self.home / "ho.md"
        ho_file.write_text(ho_text, encoding="utf-8")
        pub = subprocess.run(
            [str(ROOT / "bin" / ("conflux.cmd" if os.name == "nt" else "conflux")),
             "handoff", "publish", "--dir", str(ho_dir), "--file", str(ho_file)],
            text=True, capture_output=True, env=self._env(),
        )
        self.assertEqual(pub.returncode, 0, pub.stderr)
        ver = subprocess.run(
            [str(ROOT / "bin" / ("conflux.cmd" if os.name == "nt" else "conflux")),
             "handoff", "verify", "--dir", str(ho_dir), "--file", str(ho_file)],
            text=True, capture_output=True, env=self._env(),
        )
        self.assertEqual(ver.returncode, 0, ver.stderr)

        # Invalidate a with changedScope=["mod_a"] -> invalidates b (dep) & h (dep+scope), keeps u passed!
        inv = self.cli(
            "accept", use_wrapper=True, **self.write, node="a", state="returned",
            evidence="rework-a", changedScope=["mod_a"],
        )
        st = self.cli("status", use_wrapper=True)["nodes"]
        self.assertEqual(st["a"]["acceptance"], "returned")
        self.assertEqual(st["b"]["acceptance"], "void")
        self.assertEqual(st["h"]["acceptance"], "void")
        self.assertEqual(st["u"]["acceptance"], "passed")
        self.assertGreater(inv["version"], fb2["version"])

    def test_cross_run_shared_pool_same_name_isolation_and_intent(self):
        now = int(time.time())
        pool_a = dict(sharedPool="team-a", balance=10, closing=2, expires=now + 3600, unit="credits")
        pool_b = dict(sharedPool="team-b", balance=10, closing=2, expires=now + 3600, unit="credits")
        # Run 1 holds 5 on pool key "p1" (persisted sharedPool="team-a")
        self.cli("freeze", **self.freeze)
        d1 = self.cli(
            "dispatch", **self.write, node="a", action="make-1", target="t1",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p1", cost=5, seconds=10)],
            pools={"p1": pool_a},
        )
        # Run 2 uses alias "p2" sharing "team-a": free = 10 - 2 - 5 = 3 -> cost 4 fails, cost 3 succeeds
        self.key["run"] = "r-cross-share"
        self.write = dict(owner="coord1", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        self.cli(
            "dispatch", True, **self.write, node="a", action="make-2", target="t2",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p2", cost=4, seconds=10)],
            pools={"p2": pool_a},
        )
        # Run 3 uses SAME pool key "p1" but DIFFERENT sharedPool "team-b": must NOT deduct team-a!
        self.key["run"] = "r-same-name-diff-pool"
        self.write = dict(owner="coord1", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        d3 = self.cli(
            "dispatch", **self.write, node="a", action="make-3", target="t3",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p1", cost=4, seconds=10)],
            pools={"p1": pool_b},
        )
        self.assertEqual(d3["agent"], "codex")
        # Run 4 uses intent with sharedPool="team-c": must recognize sharedPool and deduct across runs
        self.key["run"] = "r-intent-share"
        self.write = dict(owner="coord1", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        self.cli(
            "intent", **self.write, node="a", action="ext-1", attempt="att-int-1", target="ext-t1",
            pool="p1", sharedPool="team-c", reserve=6, balance=10, closing=2, expires=now + 3600, authorized=True,
        )
        # Run 5 dispatches on alias "p2" sharing "team-c": free = 10 - 2 - 6 = 2 -> cost 3 fails, cost 2 succeeds
        self.key["run"] = "r-intent-follow"
        self.write = dict(owner="coord1", epoch=1, version=1)
        self.cli("freeze", **self.freeze)
        pool_c = dict(sharedPool="team-c", balance=10, closing=2, expires=now + 3600, unit="credits")
        self.cli(
            "dispatch", True, **self.write, node="a", action="make-5", target="t5",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p2", cost=3, seconds=10)],
            pools={"p2": pool_c},
        )
        d5 = self.cli(
            "dispatch", **self.write, node="a", action="make-5", target="t5",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p2", cost=2, seconds=10)],
            pools={"p2": pool_c},
        )
        self.assertEqual(d5["agent"], "codex")
        self.assertTrue(d1["attempt"])

    def test_cross_pool_coord_reserve_dedup_release_budget_and_alias_missing(self):
        now = int(time.time())
        nodes = {"a": self.card | dict(stage="impl"), "b": self.card | dict(stage="impl")}
        self.cli("freeze", **(self.freeze | dict(
            nodes=nodes, coordPool="p_coord",
            budget={"p_exec": 20, "p_coord": 5, "p_alt": 20},
            stageBudgets={"impl": {"cap": 10, "p_exec": 8, "p_coord": 4}},
        )))
        exec_pool = dict(sharedPool="team-exec", balance=20, closing=2, expires=now + 3600, unit="credits")
        coord_pool = dict(sharedPool="team-coord", balance=6, closing=2, expires=now + 3600, unit="credits",
                          reserves={"coordinate": 2})
        # A zero-cost worker cannot bypass a depleted pool via positive coordinator cost.
        self.cli(
            "dispatch", True, **self.write, node="a", action="make-a", target="ta",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p_exec", cost=0, coordCost=1)],
            pools={"p_exec": exec_pool | dict(balance=2), "p_coord": coord_pool},
        )
        # Missing coordPool in pools when coordCost > 0 MUST NOT silently skip deduction (both dispatch & intent)!
        self.cli(
            "dispatch", True, **self.write, node="a", action="make-a", target="ta",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p_exec", cost=3, coordCost=2, seconds=10)],
            pools={"p_exec": exec_pool},
        )
        self.cli(
            "intent", True, **self.write, node="a", action="make-a", attempt="att-no-coord", target="ta",
            pool="p_exec", reserve=3, coordReserve=2, balance=20, closing=2, expires=now + 3600, authorized=True,
        )
        # Valid cross-pool dispatch: exec=3 on p_exec (team-exec), coord=2 on p_coord (team-coord)
        d1 = self.cli(
            "dispatch", **self.write, node="a", action="make-a", target="ta",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p_exec", cost=3, coordCost=2, seconds=10)],
            pools={"p_exec": exec_pool, "p_coord": coord_pool},
        )
        self.write.update(version=d1["version"])
        # While node a is unknown (locked), node b in SAME run sees p_coord stage remaining locked at 4 - 2 = 2!
        self.cli(
            "dispatch", True, **self.write, node="b", action="make-b-locked", target="tb-locked",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p_exec", cost=2, coordCost=3, seconds=10)],
            pools={"p_exec": exec_pool, "p_coord": coord_pool},
        )
        # While node a is unknown (locked), Run 2 on alias sharing team-coord sees coordReserve=2 held & deduped!
        # team-coord: balance=6, closing=2, reserves={coordinate:2}, active coordReserve=2 -> coord_need=0, free=2!
        self.key["run"] = "r-coord-hold-check"
        w2 = dict(owner="coord1", epoch=1, version=1)
        self.cli("freeze", **(self.freeze | dict(budget={"p_c2": 20})))
        self.cli(
            "dispatch", True, **w2, node="a", action="use-c", target="tc",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p_c2", cost=3, seconds=10)],
            pools={"p_c2": coord_pool},
        )
        ok_c2 = self.cli(
            "dispatch", **w2, node="a", action="use-c", target="tc",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p_c2", cost=2, seconds=10)],
            pools={"p_c2": coord_pool},
        )
        self.assertEqual(ok_c2["agent"], "codex")
        # Back to Run 1: absent receipt WITHOUT actual releases both pools & budgets, and retry switches pool!
        self.key["run"] = "r1"
        retry_q = dict(
            node="a", action="make-a", target="ta", spec=str(self.spec), authorized=True,
            candidates=[
                self._cand(pool="p_exec", channel="c1", cost=3, coordCost=2, seconds=10),
                self._cand(route=["alpha", "m1", "alpha-m1"], pool="p_alt", channel="c2", cost=3, coordCost=2, seconds=10),
            ],
            pools={"p_exec": exec_pool, "p_alt": dict(sharedPool="team-alt", balance=20, closing=2, expires=now + 3600, unit="credits"), "p_coord": coord_pool},
        )
        ret = self.cli(
            "receipt", **self.write, node="a", attempt=d1["attempt"], dispatch=d1["dispatch"],
            message="m-abs", result="absent", stopped=True, evidence="not-started", retry=retry_q,
        )
        self.assertEqual(ret["agent"], "alpha")
        self.write.update(version=ret["version"])
        # Because absent without actual released coordReserve=2, p_coord stage budget still has full 4 (not 2)!
        # Settle ret with execActual=3, coordActual=2 -> p_coord stage remaining becomes 4 - 2 = 2
        rec_done = self.cli(
            "receipt", **self.write, node="a", attempt=ret["attempt"], dispatch=ret["dispatch"],
            message="m-done", result="done", stopped=True, evidence="ok", execActual=3, coordActual=2,
        )
        self.write.update(version=rec_done["version"])
        # Now node b tries coordCost=3 on p_coord -> exceeds p_coord stage remaining (4 - 2 = 2) -> rejected!
        self.cli(
            "dispatch", True, **self.write, node="b", action="make-b", target="tb",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p_exec", cost=2, coordCost=3, seconds=10)],
            pools={"p_exec": exec_pool, "p_coord": coord_pool},
        )
        # coordCost=2 fits both p_coord stage remaining (2) and stage cap remaining (10 - 5 = 5)!
        d_b = self.cli(
            "dispatch", **self.write, node="b", action="make-b", target="tb",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p_exec", cost=2, coordCost=2, seconds=10)],
            pools={"p_exec": exec_pool, "p_coord": coord_pool},
        )
        self.assertEqual(d_b["costs"], dict(coord=2, exec=2, total=4))

    def test_trend_real_balance_stage_cap_and_cross_currency_guards(self):
        now = int(time.time())
        nodes = {"a": self.card | dict(stage="impl"), "b": self.card | dict(stage="impl")}
        self.cli("freeze", **(self.freeze | dict(
            nodes=nodes, budget={"p1": 100, "p2": 100},
            stageBudgets={"impl": {"cap": 6, "p1": 5, "p2": 5}},
        )))
        # 1. Pool p1 has real balance=90/100 (healthy!), even though stage cap is 6 and p1 limit is 5.
        # Trend MUST use real pool balance (88), NOT stage-truncated 5!
        healthy_usd = dict(balance=90, closing=2, capacity=100, windowSeconds=18000,
                           resetAt=now + 14400, expires=now + 14400, unit="USD")
        healthy_cny = dict(balance=90, closing=2, capacity=100, windowSeconds=18000,
                           resetAt=now + 14400, expires=now + 14400, unit="CNY")
        d1 = self.cli(
            "dispatch", **self.write, node="a", action="make-a", target="ta",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p1", cost=4, seconds=10)],
            pools={"p1": healthy_usd, "p2": healthy_usd},
        )
        self.assertIn("池裕度健康", d1["reason"])
        self.assertEqual(d1["credibility"]["trend"], "derived")
        self.write.update(version=d1["version"])
        rec1 = self.cli(
            "receipt", **self.write, node="a", attempt=d1["attempt"], dispatch=d1["dispatch"],
            message="m1", result="done", stopped=True, evidence="ok", actual=4,
        )
        self.write.update(version=rec1["version"])
        # 2. Cross-currency mixing under shared stage cap is forbidden (p1 was USD, p2 is CNY)!
        self.cli(
            "dispatch", True, **self.write, node="b", action="make-b", target="tb",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p2", cost=2, seconds=10)],
            pools={"p1": healthy_usd, "p2": healthy_cny},
        )
        # 3. Same currency p2 (USD): per-pool limit is 5, but shared stage cap=6 leaves only 6-4=2 -> cost=3 fails, cost=2 passes!
        self.cli(
            "dispatch", True, **self.write, node="b", action="make-b", target="tb",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p2", cost=3, seconds=10)],
            pools={"p1": healthy_usd, "p2": healthy_usd},
        )
        d2 = self.cli(
            "dispatch", **self.write, node="b", action="make-b", target="tb",
            spec=str(self.spec), authorized=True,
            candidates=[self._cand(pool="p2", cost=2, seconds=10)],
            pools={"p1": healthy_usd, "p2": healthy_usd},
        )
        self.assertEqual(d2["agent"], "codex")

        # 4. Missing burnUnit / unit conflict / untrusted burnSource cannot fabricate credible trend,
        #    while legacy unitless single-pool remains credible!
        from conflux_routing import trend_assessment
        self.assertFalse(trend_assessment(dict(balance=80, burnRate=5, resetAt=now + 3600, unit="USD"), 78, now)["credible"])
        self.assertFalse(trend_assessment(dict(balance=80, burnRate=5, burnUnit="USD", resetAt=now + 3600), 78, now)["credible"])
        self.assertFalse(trend_assessment(dict(balance=80, capacity=100, windowSeconds=3600, resetAt=now + 1800, unit="USD", currency="CNY"), 78, now)["credible"])
        self.assertFalse(trend_assessment(dict(balance=120, capacity=100, windowSeconds=3600, resetAt=now + 1800), 118, now)["credible"])
        self.assertFalse(trend_assessment(dict(balance=80, capacity=100, windowSeconds=3600, resetAt=now + 1800, burnSource="estimated"), 78, now)["credible"])
        legacy_trend = trend_assessment(dict(balance=80, capacity=100, windowSeconds=18000, resetAt=now + 14400), 78, now)
        self.assertTrue(legacy_trend["credible"])
        self.assertEqual(legacy_trend["status"], "derived")

        # 5. Cross-pool exec (USD) + coordPool (CNY) with coordCost > 0 MUST NOT mix currencies!
        self.key["run"] = "r-cross-cur-coord"
        self.write = dict(owner="coord1", epoch=1, version=1)
        self.cli("freeze", **(self.freeze | dict(coordPool="p2", budget={"p1": 50, "p2": 50})))
        self.cli(
            "dispatch", True, **self.write, node="a", action="mc", target="tc", spec=str(self.spec),
            authorized=True, candidates=[self._cand(pool="p1", cost=2, coordCost=1)],
            pools={"p1": healthy_usd, "p2": healthy_cny},
        )

        # 6. Progress never sums different currencies into a single measured total
        self.key["run"] = "r-multi-cur-prog"
        self.write = dict(owner="coord1", epoch=1, version=1)
        self.cli("freeze", **(self.freeze | dict(nodes={"a": self.card, "b": self.card}, budget={"p1": 50, "p2": 50})))
        da = self.cli("dispatch", **self.write, node="a", action="ma", target="ta-mc", spec=str(self.spec),
                      authorized=True, candidates=[self._cand(pool="p1", cost=2)], pools={"p1": healthy_usd})
        self.write.update(version=da["version"])
        ra = self.cli("receipt", **self.write, node="a", attempt=da["attempt"], dispatch=da["dispatch"],
                      message="ma", result="done", stopped=True, evidence="ok", actual=2)
        self.write.update(version=ra["version"])
        db = self.cli("dispatch", **self.write, node="b", action="mb", target="tb-mc", spec=str(self.spec),
                      authorized=True, candidates=[self._cand(pool="p2", cost=3)], pools={"p2": healthy_cny})
        self.write.update(version=db["version"])
        self.cli("receipt", **self.write, node="b", attempt=db["attempt"], dispatch=db["dispatch"],
                 message="mb", result="done", stopped=True, evidence="ok", actual=3)
        prog = self.cli("progress")
        self.assertIn("分币种", prog)
        self.assertNotIn("总 5", prog)

    def test_default_candidates_real_entry_rework_and_medium_scope_evidence(self):
        now = int(time.time())
        nodes = {
            "a": self.card | dict(role="make", stage="impl", scope=["mod_a", "mod_b"], risk="medium"),
            "rev": self.card | dict(role="review", stage="audit", risk="high", deps=["a"]),
        }
        self.cli("freeze", use_wrapper=True, **(self.freeze | dict(
            nodes=nodes, coordPool="p2", budget={"p1": 50, "p2": 50},
            stageBudgets={"impl": {"cap": 20, "p1": 15}, "audit": 10},
        )))
        # Real bin/conflux entry using pools-only default_candidates (NO explicit candidates, NO routing.json!)
        self.assertFalse((self.home / ".config/conflux/routing.json").exists())
        pools = {
            "p1": dict(agent="codex", available=True, sharedPool="team-exec", balance=50, closing=2,
                       expires=now + 3600, unit="credits",
                       profiles=[{"model": "model-a", "effort": "low", "cost": 2, "coordCost": 1, "seconds": 10}]),
            "p2": dict(agent="alpha", available=True, sharedPool="team-coord", balance=50, closing=2,
                       expires=now + 3600, unit="credits", cost=3, seconds=15),
        }
        # Note: node a has risk="medium" so default_candidates (low-risk only) returns [] -> rejects;
        # verify on a low-risk node via real wrapper entry without candidates!
        self.key["run"] = "r-default-entry"
        self.write = dict(owner="coord1", epoch=1, version=1)
        self.cli("freeze", use_wrapper=True, **(self.freeze | dict(
            nodes={"a": self.card | dict(stage="impl", scope=["mod_a", "mod_b"], risk="low"),
                   "m": self.card | dict(stage="qa", scope=["mod_a", "mod_b"], risk="medium", deps=["a"])},
            coordPool="p2", budget={"p1": 50, "p2": 50},
            stageBudgets={"impl": {"cap": 20, "p1": 15}, "qa": 10},
        )))
        d1 = self.cli("dispatch", use_wrapper=True, **self.write, node="a", action="act-1", target="t1",
                      spec=str(self.spec), authorized=True, pools=pools)
        self.assertEqual(d1["agent"], "codex")
        self.assertEqual(d1["model"], "model-a")
        self.assertEqual(d1["costs"], dict(coord=1, exec=2, total=3))
        self.write.update(version=d1["version"])
        r1 = self.cli("receipt", use_wrapper=True, **self.write, node="a", attempt=d1["attempt"],
                      dispatch=d1["dispatch"], message="m1", result="done", stopped=True,
                      evidence="ev1", execActual=2, coordActual=1)
        self.write.update(version=r1["version"])
        # Return node a and rework twice (round 3 requires fresh=True!)
        ret1 = self.cli("accept", use_wrapper=True, **self.write, node="a", state="returned", evidence="fix-1")
        self.write.update(version=ret1["version"])
        d2 = self.cli("dispatch", use_wrapper=True, **self.write, node="a", action="act-2", target="t1",
                      spec=str(self.spec), authorized=True, reworkConfirmed=True, pools=pools)
        self.write.update(version=d2["version"])
        r2 = self.cli("receipt", use_wrapper=True, **self.write, node="a", attempt=d2["attempt"],
                      dispatch=d2["dispatch"], message="m2", result="done", stopped=True,
                      evidence="ev2", execActual=2, coordActual=1)
        self.write.update(version=r2["version"])
        ret2 = self.cli("accept", use_wrapper=True, **self.write, node="a", state="returned", evidence="fix-2")
        self.write.update(version=ret2["version"])
        d3 = self.cli("dispatch", use_wrapper=True, **self.write, node="a", action="act-3", target="t1",
                      spec=str(self.spec), authorized=True, reworkConfirmed=True, pools=pools)
        self.write.update(version=d3["version"])
        r3 = self.cli("receipt", use_wrapper=True, **self.write, node="a", attempt=d3["attempt"],
                      dispatch=d3["dispatch"], message="m3", result="done", stopped=True,
                      evidence="ev3", execActual=2, coordActual=1)
        self.write.update(version=r3["version"])
        ret3 = self.cli("accept", use_wrapper=True, **self.write, node="a", state="returned", evidence="fix-3")
        self.write.update(version=ret3["version"])
        # Round 4 after 3 done attempts MUST require fresh=True
        self.cli("dispatch", True, use_wrapper=True, **self.write, node="a", action="act-4", target="t1",
                 spec=str(self.spec), authorized=True, reworkConfirmed=True, pools=pools)
        d4 = self.cli("dispatch", use_wrapper=True, **self.write, node="a", action="act-4", target="t1",
                      spec=str(self.spec), authorized=True, reworkConfirmed=True, fresh=True, pools=pools)
        self.write.update(version=d4["version"])
        r4 = self.cli("receipt", use_wrapper=True, **self.write, node="a", attempt=d4["attempt"],
                      dispatch=d4["dispatch"], message="m4", result="done", stopped=True,
                      evidence="ev4", execActual=2, coordActual=1)
        self.write.update(version=r4["version"])
        acc2 = self.cli("accept", use_wrapper=True, **self.write, node="a", state="passed",
                        screen=True, independent=True, review="APPROVE", evidence="ok-a")
        self.write.update(version=acc2["version"])
        # Medium-risk node m with frozen scope=["mod_a", "mod_b"]: partial/mismatched incremental scope MUST fail!
        dm = self.cli("dispatch", use_wrapper=True, **self.write, node="m", action="act-m", target="tm",
                      spec=str(self.spec), authorized=True,
                      candidates=[self._cand(pool="p1", risks=["medium"], cost=2, seconds=5)], pools=pools)
        self.write.update(version=dm["version"])
        rm = self.cli("receipt", use_wrapper=True, **self.write, node="m", attempt=dm["attempt"],
                      dispatch=dm["dispatch"], message="mm", result="done", stopped=True, evidence="ev-m", actual=2)
        self.write.update(version=rm["version"])
        self.cli("accept", True, use_wrapper=True, **self.write, node="m", state="passed",
                 screen=True, independent=True, review="APPROVE", evidence="inc-partial",
                 incremental=True, scope=["mod_a"])
        self.cli("accept", True, use_wrapper=True, **self.write, node="m", state="passed",
                 screen=True, independent=True, review="APPROVE", evidence="inc-wrong",
                 incremental=True, scope=["mod_a", "other"])
        am = self.cli("accept", use_wrapper=True, **self.write, node="m", state="passed",
                      screen=True, independent=True, review="APPROVE", evidence="inc-full-scope",
                      incremental=True, scope=["mod_a", "mod_b"])
        self.write.update(version=am["version"])
        self.assertEqual(len(self.cli("handoff", use_wrapper=True, node="m").splitlines()), 6)
        # Preserve independent review & new-child dedicated terminal guards
        self.key["run"] = "r-guards-preserve"
        self.write = dict(owner="coord1", epoch=1, version=1)
        self.cli("freeze", use_wrapper=True, **(self.freeze | dict(
            nodes={"rev": self.card | dict(role="review", risk="medium", worktree="new-child")},
        )))
        self.cli("dispatch", True, use_wrapper=True, **self.write, node="rev", action="rev1", target="trev",
                 spec=str(self.spec), authorized=True,
                 candidates=[self._cand(pool="p1", ability=["review", "code", "M"], risks=["medium"], independent=True)],
                 pools=pools)
        self.cli("dispatch", True, use_wrapper=True, **self.write, node="rev", action="rev1", target="trev",
                 spec=str(self.spec), authorized=True, **{"from": "orca_session_id:bad"},
                 candidates=[self._cand(pool="p1", ability=["review", "code", "M"], risks=["medium"], independent=True)],
                 pools=pools)
