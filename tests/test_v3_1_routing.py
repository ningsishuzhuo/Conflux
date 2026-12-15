import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

import conflux_routing
from conflux_routing import _active_pool_holds, _fill_trusted_pools, remaining, select
from conflux_state import Reason, initial, reason

ROOT = Path(__file__).resolve().parents[1]
FUTURE = 4000000000
NOW_ISO = "2026-11-26T10:00:00Z"


def _card(**kw):
    base = dict(goal="g", inputs="i", output="o", evidence="e", risk="low",
                permission="read", deps=[], role="make", domain="code", difficulty="M")
    return dict(base, **kw)


def _attempt(aid, result=None, **kw):
    a = dict(attempt=aid, pool="p", reserve=1, start=0, epoch=1)
    if result is not None:
        a["result"] = result
    return dict(a, **kw)


def _runs(attempts, **run_kw):
    s = dict(protocol="2.3", nodes={"a": dict(card=_card(), attempts=list(attempts))})
    s.update(run_kw)
    return {"run": s}


class ActivePoolHoldsTests(unittest.TestCase):
    def test_done_without_actual_releases_exec_and_coord_holds(self):
        runs = _runs([
            _attempt("d1", "done"),
            _attempt("d2", "done", coordReserve=2, coordPool="q"),
            _attempt("a1", "absent"),
            _attempt("s1", "done", actual=3),
        ])
        self.assertEqual(list(_active_pool_holds(runs, "p")), [])

    def test_open_attempts_still_hold_in_open_run(self):
        for result in (None, "unknown", "launching", "running"):
            with self.subTest(result=result):
                runs = _runs([_attempt("x", result)])
                holds = list(_active_pool_holds(runs, "p"))
                self.assertEqual([amt for amt, _, kind, _ in holds], [1])
                self.assertEqual(holds[0][2], "exec")

    def test_closed_runs_never_hold_even_for_open_results(self):
        for flags in (dict(status="closed"), dict(status="archived"),
                      dict(sealed=True), dict(closed=True), dict(archived=True)):
            with self.subTest(flags=flags):
                runs = _runs([_attempt("u", "unknown"),
                              _attempt("n"),
                              _attempt("c", "unknown", coordReserve=2, coordPool="q")], **flags)
                self.assertEqual(list(_active_pool_holds(runs, "p")), [])

    def test_unknown_cross_pool_coord_hold_preserved_in_open_run(self):
        runs = _runs([_attempt("u", "unknown", coordReserve=2, coordPool="q")])
        holds = list(_active_pool_holds(runs, "q"))
        self.assertEqual([(amt, kind) for amt, _, kind, _ in holds], [(2, "coord")])

    def test_historical_done_attempts_do_not_leak_balance(self):
        runs = _runs([_attempt(f"d{i}", "done") for i in range(15)])
        pool = dict(balance=10, closing=0, expires=FUTURE)
        self.assertEqual(remaining("p", pool, runs, now=1000), 10)

    def test_open_attempts_still_deduct_balance(self):
        runs = _runs([_attempt(f"u{i}", "unknown") for i in range(3)])
        pool = dict(balance=10, closing=0, expires=FUTURE)
        self.assertEqual(remaining("p", pool, runs, now=1000), 7)


class SelectRejectAttributionTests(unittest.TestCase):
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
        self.spec = self.home / "spec.txt"
        self.spec.write_text("task", encoding="utf-8")

    def _state_q(self, route, pool_cfg, **cand_changes):
        s = initial(dict(project="demo", task="test", run="r1", confirmed=True,
                         owner="coord", nodes={"a": _card()}, decisions=[],
                         next="make", title="test", contract="test",
                         budget={"p": 20}, qualifications=[]))
        cand = dict(route=route, pool="p", channel="one", available=True,
                    allowed=True, local=True, tools=[], ability=["make", "code", "M"],
                    permissions=["read"], risks=["low"], cost=2, seconds=5, quality=1)
        cand.update(cand_changes)
        s["qualifications"] = [cand]
        q = dict(node="a", action="make", target="out", spec=str(self.spec),
                 authorized=True, pools={"p": pool_cfg})
        return s, q

    def _run_select(self, s, q):
        err = io.StringIO()
        with patch.dict(os.environ, {"CONFLUX_POLICY": str(ROOT / "policy.json")}), \
                patch.object(conflux_routing, "check_channel", return_value=(True, None)), \
                patch.object(conflux_routing, "verify_candidate_catalog",
                             return_value=(True, "example", None)), \
                redirect_stderr(err):
            with self.assertRaises(Reason) as error:
                select(s, q, {"x": s})
        self.assertEqual(reason(error.exception), "no_eligible_candidate")
        return err.getvalue()

    def test_exhausted_pool_reports_pool_not_capability(self):
        s, q = self._state_q(["codex", "default", "example"],
                             dict(balance=1, closing=1, expires=FUTURE))
        err = self._run_select(s, q)
        self.assertIn("rejected=pool:1", err)
        self.assertNotIn("capability", err)

    def test_paid_without_grant_reports_paid(self):
        s, q = self._state_q(["claude", "default", "example"],
                             dict(balance=10, closing=1, currency="USD", expires=FUTURE))
        err = self._run_select(s, q)
        self.assertIn("rejected=paid:1", err)

    def test_currency_mismatch_reports_unit(self):
        s, q = self._state_q(["codex", "default", "example"],
                             dict(balance=10, closing=1, currency="USD", expires=FUTURE),
                             currency="EUR")
        err = self._run_select(s, q)
        self.assertIn("rejected=unit:1", err)


class PoolMeasurementCollectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.meas = self.home / "pool_measurements.json"
        self.policy = self.home / "policy.json"
        self.policy.write_text(json.dumps({
            "routes": [dict(agent="codex", profile="default", model="example",
                            billing="low_cost", keep_open_default=False, pool="main")],
            "pools": {"main": {"billing": "low_cost"}, "aux": {"unmetered": True}},
        }), encoding="utf-8")
        self.ledger = self.home / "ledger.jsonl"
        patcher = patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "CONFLUX_POOL_MEASUREMENTS": str(self.meas),
            "ORCA_AGENT_SESSION_ID": "", "CONFLUX_COORD_HANDLE": ""})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CONFLUX_ROUTING", None)

    def _cli(self, *args):
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                   CONFLUX_POOL_MEASUREMENTS=str(self.meas))
        env.pop("CONFLUX_ROUTING", None)
        return subprocess.run(
            [sys.executable, str(ROOT / "conflux.py"), "usage",
             "--ledger", str(self.ledger), "--now", NOW_ISO, *args],
            capture_output=True, text=True, env=env, cwd=str(ROOT))

    def test_cli_collect_then_zero_json_fill(self):
        snap = dict(balance=42, closing=3, expires=FUTURE, available=True)
        result = self._cli("--policy", str(self.policy), "--collect-measurement",
                           "main=" + json.dumps(snap))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["pool_measurements"],
                         "pool_measurements.json")
        self.assertEqual(json.loads(self.meas.read_text()), {"main": snap})
        # Zero-JSON closure: managed dispatch pools backfill from the file.
        from conflux_policy import load_policy
        routes, pool_cfg = load_policy(self.policy)
        q = {}
        _fill_trusted_pools(q, dict(protocol="2.3", budget={"main": 100}),
                            routes, pool_cfg, None)
        self.assertEqual(q["pools"]["main"], snap)

    def test_collect_merges_without_dropping_existing_pools(self):
        first = self._cli("--policy", str(self.policy), "--collect-measurement",
                          'main={"balance":42,"closing":3,"expires":4000000000}')
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self._cli("--policy", str(self.policy), "--collect-measurement",
                           'aux={"balance":7}')
        self.assertEqual(second.returncode, 0, second.stderr)
        data = json.loads(self.meas.read_text())
        self.assertEqual(data["main"]["balance"], 42)
        self.assertEqual(data["aux"], {"balance": 7})

    def test_collect_rejects_unconfigured_pool_and_writes_nothing(self):
        result = self._cli("--policy", str(self.policy), "--collect-measurement",
                           'ghost={"balance":1,"closing":0,"expires":4000000000}')
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.meas.exists())

    def test_collect_refuses_symlink_target(self):
        real = self.home / "real.json"
        real.write_text("{}", encoding="utf-8")
        try:
            self.meas.symlink_to(real)
        except OSError as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        result = self._cli("--policy", str(self.policy), "--collect-measurement",
                           'main={"balance":1}')
        self.assertEqual(result.returncode, 2)
        self.assertEqual(real.read_text(), "{}")

    def test_collect_rejects_invalid_snapshot_values(self):
        for spec in ('main={"balance":true}', 'main={"balance":-1}',
                     'main={"nope":1}', 'main={bad'):
            with self.subTest(spec=spec):
                result = self._cli("--policy", str(self.policy),
                                   "--collect-measurement", spec)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse(self.meas.exists())

    def test_preflight_alone_never_writes_measurements(self):
        result = self._cli("--preflight", "--policy", str(self.policy))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.meas.exists())

    def test_unmeasured_spectator_coord_pool_does_not_block_low_cost_dispatch(self):
        from conflux_routing import select
        from conflux_state import workspace as _ws
        import time as _time
        policy_data = {
            "routes": [
                dict(agent="dsh", profile="default", model="default",
                     billing="low_cost", keep_open_default=False),
                dict(agent="antigravity", profile="default", model="default",
                     billing="subscription", keep_open_default=False),
            ]
        }
        self.policy.write_text(json.dumps(policy_data), encoding="utf-8")
        cache = self.home / ".local/state/conflux/v2/catalog_cache.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        now = int(_time.time())
        cache.write_text(json.dumps({
            f"local:{a}": dict(
                agent=a, environment="local", status="ok", cachedAt=now,
                models=[dict(id="default", resolvedModel="default",
                             efforts=[], effortsKnown=True)],
            )
            for a in ("dsh", "antigravity")
        }), encoding="utf-8")
        spec = self.home / "spec.txt"
        spec.write_text("review spec", encoding="utf-8")
        card = dict(goal="g", inputs="i", output="o", evidence="e", risk="medium",
                    permission="read", deps=[], role="review", domain="code", difficulty="M")
        quals = [
            dict(route=["dsh", "default", "default"], pool="dsh", channel="local",
                 allowed=True, available=True, local=True, independent=True,
                 ability=["review", "code", "M"], tools=[], permissions=["read"],
                 risks=["low", "medium"], cost=1, seconds=60, quality=1),
            dict(route=["antigravity", "default", "default"], pool="antigravity", channel="local",
                 allowed=True, available=True, local=True, independent=True,
                 ability=["review", "code", "M"], tools=[], permissions=["read"],
                 risks=["low", "medium"], cost=1, seconds=60, quality=1),
        ]
        state = dict(
            protocol="2.3", scope=["u", "h", "p", "t"], run="r", owner="coord",
            epoch=1, version=1, coordPool="antigravity",
            workspace=_ws(),
            budget={"dsh": 100, "antigravity": 100},
            nodes={"n1": dict(card=card, acceptance="pending", attempts=[], feedback=[])},
            qualifications=quals,
        )
        req = dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1,
                   node="n1", action="review", target="t1", spec=str(spec),
                   authorized=True, userDirective="use dsh")
        with patch.dict(os.environ, {"CONFLUX_POLICY": str(self.policy),
                                     "CONFLUX_CATALOG_CACHE": str(cache)}):
            req_copy = dict(req)
            select(state, req_copy, {})
            self.assertEqual(req_copy["plan"]["route"]["agent"], "dsh")
            # If only the unmeasured pool is in budget, still fail-closed with missing_measurement.
            state_only_agy = dict(state, budget={"antigravity": 100})
            with self.assertRaises(Reason) as error:
                select(state_only_agy, dict(req), {})
            self.assertEqual(reason(error.exception), "missing_measurement:antigravity.balance")


if __name__ == "__main__":
    unittest.main()
