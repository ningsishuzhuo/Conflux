import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from conflux_routing import _fill_trusted_pools
from conflux_state import Reason, _V2_SCHEMAS, execute, initial, mutate, reason

FUTURE = 4000000000


def _card(**kw):
    base = dict(goal="g", inputs="i", output="o", evidence="e", risk="low",
                permission="read", deps=[], role="make", domain="code", difficulty="M")
    return dict(base, **kw)


def _freeze_q(owner="one", **kw):
    q = dict(project="p", task="t", run="r", confirmed=True, contract="c",
             nodes={"a": _card()}, decisions=[], next="make", title="demo",
             budget={"p": 20}, qualifications=[])
    if owner is not None:
        q["owner"] = owner
    return dict(q, **kw)


def _no_session_env():
    return {k: "" for k in ("ORCA_AGENT_SESSION_ID", "CONFLUX_COORD_HANDLE")}


class DirectMutateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = str(Path(self.tmp.name).resolve())
        self.patches = [patch.dict(os.environ, {"HOME": self.home, "USERPROFILE": self.home}),
                        patch.dict(os.environ, _no_session_env())]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        os.environ.pop("CONFLUX_ROUTING", None)

    def state(self, owner="one"):
        return initial(_freeze_q(owner))

    # --- owner / epoch / version become optional -------------------------

    def test_checkpoint_without_fence_fields_fills_and_uses_current(self):
        s = self.state()
        s["version"] = 7
        q = dict(next="review", blocker="")
        with self.assertRaises(Reason) as error:
            mutate("checkpoint", s, q, {"x": s})
        self.assertEqual(reason(error.exception), "missing_field:owner")
        q["owner"] = "one"
        mutate("checkpoint", s, q, {"x": s})
        self.assertEqual(s["next"], "review")
        self.assertEqual(q["epoch"], 1)
        self.assertEqual(q["version"], 7)

    def test_intent_without_owner_or_cursor_infers_from_session(self):
        s = self.state(owner="session:sessA")
        s["version"] = 3
        s["ownerSession"] = "sessA"
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessA", "CONFLUX_COORD_HANDLE": ""}):
            q = dict(node="a", action="make", attempt="a1", target="t", pool="p",
                     reserve=1, authorized=True,
                     pools={"p": dict(balance=10, closing=1, expires=FUTURE)})
            mutate("intent", s, q, {"x": s})
            self.assertEqual(q["owner"], "session:sessA")
            self.assertEqual(q["epoch"], 1)
            self.assertEqual(q["version"], 3)
            self.assertEqual(s["nodes"]["a"]["attempts"][-1]["attempt"], "a1")

    def test_missing_owner_without_session_fails_closed(self):
        s = self.state()
        with self.assertRaises(Reason) as error:
            mutate("checkpoint", s, dict(next="x"), {"x": s})
        self.assertEqual(reason(error.exception), "missing_field:owner")

    def test_explicit_stale_epoch_or_version_rejected(self):
        s = self.state()
        s["version"] = 2
        for changes in (dict(epoch=2), dict(version=1), dict(epoch=True), dict(version="2")):
            with self.subTest(changes=changes):
                with self.assertRaises(Reason) as error:
                    mutate("checkpoint", s, dict(owner="one", **changes, next="x"), {"x": s})
                self.assertEqual(reason(error.exception), "stale_owner_or_version")

    # --- session fencing: same owner name, different session ------------

    def test_same_owner_name_different_session_rejected(self):
        s = self.state(owner="session:sessA")
        s["ownerSession"] = "sessA"
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessB", "CONFLUX_COORD_HANDLE": ""}):
            with self.assertRaises(Reason) as error:
                mutate("checkpoint", s, dict(owner="session:sessA", next="x"), {"x": s})
            self.assertEqual(reason(error.exception), "stale_owner_or_version")

    def test_bound_run_rejects_write_without_session_even_with_owner(self):
        s = self.state(owner="one")
        s["ownerSession"] = "sessA"
        with self.assertRaises(Reason) as error:
            mutate("checkpoint", s, dict(owner="one", next="x"), {"x": s})
        self.assertEqual(reason(error.exception), "stale_owner_or_version")

    def test_wrong_owner_name_rejected(self):
        s = self.state()
        with self.assertRaises(Reason) as error:
            mutate("checkpoint", s, dict(owner="other", next="x"), {"x": s})
        self.assertEqual(reason(error.exception), "stale_owner_or_version")

    def test_coord_handle_is_fallback_session_source(self):
        s = self.state(owner="session:handle1")
        s["ownerSession"] = "handle1"
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "", "CONFLUX_COORD_HANDLE": "handle1"}):
            mutate("checkpoint", s, dict(next="ok"), {"x": s})
            self.assertEqual(s["next"], "ok")

    def test_orca_session_wins_over_coord_handle(self):
        s = self.state(owner="session:sessA")
        s["ownerSession"] = "sessA"
        env = {"ORCA_AGENT_SESSION_ID": "sessA", "CONFLUX_COORD_HANDLE": "sessB"}
        with patch.dict(os.environ, env):
            mutate("checkpoint", s, dict(owner="session:sessA", next="ok"), {"x": s})
            self.assertEqual(s["next"], "ok")

    # --- claim rebinds the session and bumps epoch -----------------------

    def test_claim_updates_owner_session_and_epoch(self):
        s = self.state(owner="one")
        s["version"] = 4
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessNew", "CONFLUX_COORD_HANDLE": ""}):
            mutate("claim", s, dict(owner="one", stopped=True, reconciled=True, new="two"), {"x": s})
            self.assertEqual(s["owner"], "two")
            self.assertEqual(s["epoch"], 2)
            self.assertEqual(s["ownerSession"], "sessNew")
        with self.assertRaises(Reason) as error:
            mutate("checkpoint", s, dict(owner="two", next="x"), {"x": s})
        self.assertEqual(reason(error.exception), "stale_owner_or_version")
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessNew", "CONFLUX_COORD_HANDLE": ""}):
            mutate("checkpoint", s, dict(owner="two", next="after"), {"x": s})
            self.assertEqual(s["next"], "after")

    def test_claim_without_owner_derives_session_owner(self):
        s = self.state(owner="session:sessA")
        s["ownerSession"] = "sessA"
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessA", "CONFLUX_COORD_HANDLE": ""}):
            mutate("claim", s, dict(stopped=True, reconciled=True, new="two"), {"x": s})
            self.assertEqual(s["owner"], "two")
            self.assertEqual(s["epoch"], 2)

    # --- unbound runs must claim-bind before session writes (H2) ---------

    def test_unbound_run_rejects_session_write_until_claim_binds(self):
        s = self.state(owner="one")
        self.assertNotIn("ownerSession", s)
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessNew", "CONFLUX_COORD_HANDLE": ""}):
            with self.assertRaises(Reason) as error:
                mutate("checkpoint", s, dict(owner="one", next="x"), {"x": s})
            self.assertEqual(reason(error.exception), "stale_owner_or_version")
            mutate("claim", s, dict(owner="one", stopped=True, reconciled=True, new="two"), {"x": s})
            self.assertEqual(s["ownerSession"], "sessNew")
            self.assertEqual(s["epoch"], 2)
            mutate("checkpoint", s, dict(owner="two", next="after"), {"x": s})
            self.assertEqual(s["next"], "after")
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessOther", "CONFLUX_COORD_HANDLE": ""}):
            with self.assertRaises(Reason) as error:
                mutate("checkpoint", s, dict(owner="two", next="y"), {"x": s})
            self.assertEqual(reason(error.exception), "stale_owner_or_version")

    def test_claim_bound_run_without_session_rejected(self):
        s = self.state(owner="one")
        s["ownerSession"] = "sessA"
        with self.assertRaises(Reason) as error:
            mutate("claim", s, dict(owner="one", stopped=True, reconciled=True, new="two"), {"x": s})
        self.assertEqual(reason(error.exception), "stale_owner_or_version")


class ExecuteFreezeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.envpatch = patch.dict(os.environ, {"HOME": str(self.home),
                                                "USERPROFILE": str(self.home), **_no_session_env()})
        self.envpatch.start()
        self.addCleanup(self.envpatch.stop)
        os.environ.pop("CONFLUX_ROUTING", None)

    def _stored(self, run="r"):
        root = self.home / ".local/state/conflux/v2"
        data = json.loads((root / "runs.json").read_bytes())["data"]
        return next(s for s in data.values() if s["run"] == run)

    def test_freeze_derives_session_owner_and_persists_binding(self):
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessA"}):
            result = execute("freeze", _freeze_q(owner=None))
        self.assertEqual(result["epoch"], 1)
        s = self._stored()
        self.assertEqual(s["owner"], "session:sessA")
        self.assertEqual(s["ownerSession"], "sessA")

    def test_freeze_with_explicit_owner_still_persists_session(self):
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessA"}):
            execute("freeze", _freeze_q(owner="one"))
        s = self._stored()
        self.assertEqual(s["owner"], "one")
        self.assertEqual(s["ownerSession"], "sessA")

    def test_freeze_without_owner_and_without_session_fails_closed(self):
        with self.assertRaises(Reason) as error:
            execute("freeze", _freeze_q(owner=None))
        self.assertEqual(reason(error.exception), "missing_field:owner")

    def test_initial_still_requires_owner(self):
        with self.assertRaises(Reason) as error:
            initial(_freeze_q(owner=None))
        self.assertEqual(reason(error.exception), "missing_field:owner")

    def test_bound_freeze_then_write_from_other_session_rejected_via_execute(self):
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessA"}):
            execute("freeze", _freeze_q(owner=None))
        q = dict(project="p", task="t", run="r", owner="session:sessA", next="blocked")
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessB"}):
            with self.assertRaises(Reason) as error:
                execute("checkpoint", dict(q))
            self.assertEqual(reason(error.exception), "stale_owner_or_version")
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessA"}):
            result = execute("checkpoint", dict(q))
            self.assertEqual(result["version"], 2)
        self.assertEqual(self._stored()["next"], "blocked")

    # --- successor freeze must not cross sessions (H1) --------------------

    def test_successor_freeze_from_other_session_rejected(self):
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessA"}):
            execute("freeze", _freeze_q(owner=None))
        successor = _freeze_q(owner="session:sessA", run="r2", parentRun="r", parentVersion=1)
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessB"}):
            with self.assertRaises(Reason) as error:
                execute("freeze", dict(successor))
            self.assertEqual(reason(error.exception), "stale_owner_or_version")
        self.assertNotIn("successor", self._stored("r"))
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessA"}):
            execute("freeze", dict(successor))
        self.assertEqual(self._stored("r")["successor"], "r2")
        self.assertEqual(self._stored("r2")["ownerSession"], "sessA")


class SchemaTests(unittest.TestCase):
    def test_write_ops_move_fence_fields_to_optional(self):
        for op in ("dispatch", "receipt", "accept", "checkpoint", "close",
                   "archive", "claim", "intent", "settle", "feedback"):
            with self.subTest(op=op):
                entry = _V2_SCHEMAS[op]
                for field in ("owner", "epoch", "version"):
                    self.assertNotIn(field, entry["required"])
                    self.assertIn(field, entry["optional"])
                for field in ("project", "task", "run"):
                    self.assertIn(field, entry["required"])

    def test_freeze_schema_keeps_owner_required(self):
        entry = _V2_SCHEMAS["freeze"]
        self.assertIn("owner", entry["required"])
        self.assertIn("budget", entry["required"])


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.base_env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                             PATH=str(self.home) + os.pathsep + os.environ["PATH"],
                             CONFLUX_POLICY=str(Path("policy.json").resolve()),
                             CONFLUX_LEDGER=str(self.home / "ledger.jsonl"),
                             **_no_session_env())
        self.base_env.pop("CONFLUX_ROUTING", None)

    def cli(self, op, payload, session="sessA", extra=None):
        env = dict(self.base_env, ORCA_AGENT_SESSION_ID=session)
        argv = [sys.executable, "conflux.py", "v2", op]
        if extra:
            argv += extra
        p = subprocess.run(argv, input=json.dumps(payload), text=True, capture_output=True,
                           encoding="utf-8", env=env, cwd=str(Path(__file__).resolve().parents[1]))
        return p

    def freeze_session(self, session="sessA"):
        p = self.cli("freeze", _freeze_q(owner=None), session=session)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_cli_checkpoint_without_fence_fields_and_expect_version_match(self):
        frozen = self.freeze_session()
        payload = dict(project="p", task="t", run="r", owner="session:sessA", next="review")
        p = self.cli("checkpoint", payload, extra=["--expect-version", str(frozen["version"])])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["version"], frozen["version"] + 1)

    def test_cli_expect_version_mismatch_rejected_as_stale(self):
        frozen = self.freeze_session()
        payload = dict(project="p", task="t", run="r", next="review")
        p = self.cli("checkpoint", payload, extra=["--expect-version", str(frozen["version"] + 9)])
        self.assertEqual(p.returncode, 2)
        self.assertIn("stale_owner_or_version", p.stderr)

    def test_cli_expect_version_with_json_version_same_ok_different_rejected(self):
        frozen = self.freeze_session()
        payload = dict(project="p", task="t", run="r", next="review", version=frozen["version"])
        p = self.cli("checkpoint", payload, extra=["--expect-version", str(frozen["version"])])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["version"], frozen["version"] + 1)
        payload = dict(project="p", task="t", run="r", next="review2", version=frozen["version"] + 9)
        p = self.cli("checkpoint", payload, extra=["--expect-version", str(frozen["version"] + 1)])
        self.assertEqual(p.returncode, 2)
        self.assertIn("invalid_field:version", p.stderr)

    def test_cli_same_owner_name_different_session_rejected(self):
        self.freeze_session(session="sessA")
        payload = dict(project="p", task="t", run="r", owner="session:sessA", next="x")
        p = self.cli("checkpoint", payload, session="sessB")
        self.assertEqual(p.returncode, 2)
        self.assertIn("stale_owner_or_version", p.stderr)

    def test_cli_write_without_session_and_without_owner_fails_closed(self):
        self.freeze_session(session="sessA")
        env = dict(self.base_env, ORCA_AGENT_SESSION_ID="", CONFLUX_COORD_HANDLE="")
        payload = dict(project="p", task="t", run="r", next="x")
        p = subprocess.run([sys.executable, "conflux.py", "v2", "checkpoint"],
                           input=json.dumps(payload), text=True, capture_output=True,
                           encoding="utf-8", env=env,
                           cwd=str(Path(__file__).resolve().parents[1]))
        self.assertEqual(p.returncode, 2)
        self.assertIn("missing_field:owner", p.stderr)

    def test_cli_legacy_explicit_fence_fields_still_work(self):
        self.freeze_session(session="sessA")
        payload = dict(project="p", task="t", run="r", owner="session:sessA",
                       epoch=1, version=1, next="legacy")
        p = self.cli("checkpoint", payload)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["version"], 2)

    def test_cli_explicit_stale_version_rejected(self):
        self.freeze_session(session="sessA")
        payload = dict(project="p", task="t", run="r", owner="session:sessA",
                       epoch=1, version=99, next="legacy")
        p = self.cli("checkpoint", payload)
        self.assertEqual(p.returncode, 2)
        self.assertIn("stale_owner_or_version", p.stderr)


class PoolMeasurementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.meas = self.home / "pool_measurements.json"
        patcher = patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home),
                                          "CONFLUX_POOL_MEASUREMENTS": str(self.meas)})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CONFLUX_ROUTING", None)

    def _route(self, agent="codex", billing="subscription", **kw):
        return dict(agent=agent, profile="default", model="example", billing=billing,
                    keep_open_default=False, **kw)

    def _routes(self, *routes):
        return {(r["agent"], r["profile"], r["model"]): r for r in routes}

    def _state(self):
        return dict(protocol="2.3", budget={"main": 100})

    def _fill(self, q, routes=None, pool_cfg=None, directive=None):
        _fill_trusted_pools(q, self._state(), routes or {}, pool_cfg or {}, directive)
        return q

    def _write_meas(self, data):
        self.meas.write_text(json.dumps(data), encoding="utf-8")

    def test_dispatch_schema_pools_optional(self):
        entry = _V2_SCHEMAS["dispatch"]
        self.assertNotIn("pools", entry["required"])
        self.assertIn("pools", entry["optional"])

    def test_autofill_from_trusted_measurements(self):
        self._write_meas({"main": dict(balance=42, closing=3, expires=FUTURE, available=True)})
        q = self._fill({})
        self.assertEqual(q["pools"]["main"],
                         dict(balance=42, closing=3, expires=FUTURE, available=True))
        q = self._fill({"pools": {"main": dict(balance=42)}})
        self.assertEqual(q["pools"]["main"]["closing"], 3)
        self.assertEqual(q["pools"]["main"]["expires"], FUTURE)

    def test_missing_measurement_fails_closed(self):
        for pools, code in [
            ({}, "missing_measurement:main.balance"),
            ({"main": dict(balance=1)}, "missing_measurement:main.closing"),
            ({"main": dict(balance=1, closing=0)}, "missing_measurement:main.expires"),
        ]:
            with self.subTest(code=code):
                with self.assertRaises(Reason) as error:
                    self._fill({"pools": dict(pools)})
                self.assertEqual(reason(error.exception), code)

    def test_measurement_override_forbidden_even_with_user_directive(self):
        self._write_meas({"main": dict(balance=42, closing=3, expires=FUTURE)})
        forged = {"pools": {"main": dict(balance=999, closing=3, expires=FUTURE)}}
        with self.assertRaises(Reason) as error:
            self._fill(dict(forged))
        self.assertEqual(reason(error.exception), "pool_measurement_override_forbidden:main")
        with self.assertRaises(Reason) as error:
            self._fill({"pools": {"main": dict(forged["pools"]["main"])}},
                       directive="user refreshed balance")
        self.assertEqual(reason(error.exception), "pool_measurement_override_forbidden:main")

    def test_forged_unmetered_rejected_for_configured_pool(self):
        cases = [
            (self._routes(self._route(pool="main")), {"agent": "codex"}),
            (self._routes(self._route()), {"agent": "codex"}),
        ]
        for routes, extra in cases:
            with self.subTest(extra=extra):
                pool = dict(extra, unmetered=True, balance=999, closing=0, expires=FUTURE)
                with self.assertRaises(Reason) as error:
                    self._fill({"pools": {"main": pool}}, routes=routes)
                self.assertEqual(reason(error.exception), "invalid_field:pools.unmetered")

    def test_unmetered_fail_closed_without_policy_trust(self):
        # Unconfigured + unmeasured pool self-claiming unmetered (H4/CASE1).
        with self.assertRaises(Reason) as error:
            self._fill({"pools": {"main": {"unmetered": True}}})
        self.assertEqual(reason(error.exception), "invalid_field:pools.unmetered")
        # Payload-claimed agent matching a low_cost route that is not bound
        # to this pool must not manufacture trust (H4/CASE2b).
        routes = self._routes(self._route(agent="dsh", billing="low_cost"))
        for pool in (dict(agent="dsh", unmetered=True, balance=1, closing=0, expires=FUTURE),
                     dict(profiles=[{"agent": "dsh"}], unmetered=True,
                          balance=1, closing=0, expires=FUTURE)):
            with self.subTest(pool=pool):
                with self.assertRaises(Reason) as error:
                    self._fill({"pools": {"main": pool}}, routes=routes)
                self.assertEqual(reason(error.exception), "invalid_field:pools.unmetered")
        with self.assertRaises(Reason) as error:
            self._fill({"pools": {"main": {"agent": "dsh"}}}, routes=routes)
        self.assertEqual(reason(error.exception), "missing_measurement:main.balance")

    def test_policy_low_cost_and_explicit_unmetered_auto_fill(self):
        q = self._fill({}, routes=self._routes(self._route(agent="dsh", billing="low_cost", pool="main")))
        self.assertIs(q["pools"]["main"]["unmetered"], True)
        q = self._fill({"pools": {"main": {"agent": "codex"}}},
                       routes=self._routes(self._route()),
                       pool_cfg={"main": {"unmetered": True}})
        self.assertIs(q["pools"]["main"]["unmetered"], True)
        q = self._fill({"pools": {"main": {"agent": "codex", "unmetered": True}}},
                       routes=self._routes(self._route(agent="dsh", billing="low_cost", pool="main")))
        self.assertIs(q["pools"]["main"]["unmetered"], True)

    def test_symlink_measurement_source_not_trusted(self):
        real = self.home / "real_measurements.json"
        real.write_text(json.dumps({"main": dict(balance=42, closing=3, expires=FUTURE)}), encoding="utf-8")
        try:
            self.meas.symlink_to(real)
        except OSError as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        with self.assertRaises(Reason) as error:
            self._fill({})
        self.assertEqual(reason(error.exception), "missing_measurement:main.balance")

    def test_symlink_parent_measurement_source_not_trusted(self):
        real_dir = self.home / "real"
        real_dir.mkdir()
        (real_dir / "pool_measurements.json").write_text(
            json.dumps({"main": dict(balance=42, closing=3, expires=FUTURE)}), encoding="utf-8")
        link_dir = self.home / "link"
        try:
            link_dir.symlink_to(real_dir, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        linked = link_dir / "pool_measurements.json"
        with patch.dict(os.environ, {"CONFLUX_POOL_MEASUREMENTS": str(linked)}):
            with self.assertRaises(Reason) as error:
                self._fill({})
            self.assertEqual(reason(error.exception), "missing_measurement:main.balance")

    def test_oversized_measurement_source_not_trusted(self):
        payload = {"main": dict(balance=42, closing=3, expires=FUTURE, pad="x" * (1024 * 1024))}
        self.meas.write_text(json.dumps(payload), encoding="utf-8")
        self.assertGreater(self.meas.stat().st_size, 1024 * 1024)
        with self.assertRaises(Reason) as error:
            self._fill({})
        self.assertEqual(reason(error.exception), "missing_measurement:main.balance")


if __name__ == "__main__":
    unittest.main()
