import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from conflux_state import Reason, execute, initial, mutate, reason, workspace

ROOT = Path(__file__).resolve().parents[1]
_NO_SESSION = {k: "" for k in ("ORCA_AGENT_SESSION_ID", "CONFLUX_COORD_HANDLE")}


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


def _session_env(session):
    return {"ORCA_AGENT_SESSION_ID": session, "CONFLUX_COORD_HANDLE": ""}


class _NoSessionBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.patches = [patch.dict(os.environ, {"HOME": str(self.home),
                                                 "USERPROFILE": str(self.home), **_NO_SESSION})]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        os.environ.pop("CONFLUX_ROUTING", None)

    def state(self, owner="one", bound=None):
        s = initial(_freeze_q(owner))
        if bound is not None:
            s["ownerSession"] = bound
        return s


class CrossSessionClaimTests(_NoSessionBase):
    def test_cross_session_claim_with_explicit_owner_succeeds(self):
        s = self.state(owner="session:sessA", bound="sessA")
        with patch.dict(os.environ, _session_env("sessB")):
            mutate("claim", s, dict(owner="session:sessA", stopped=True,
                                    reconciled=True, new="session:sessB"), {"x": s})
        self.assertEqual(s["owner"], "session:sessB")
        self.assertEqual(s["ownerSession"], "sessB")
        self.assertEqual(s["epoch"], 2)

    def test_cross_session_claim_without_owner_succeeds(self):
        s = self.state(owner="session:sessA", bound="sessA")
        with patch.dict(os.environ, _session_env("sessB")):
            mutate("claim", s, dict(stopped=True, reconciled=True, new="two"), {"x": s})
        self.assertEqual(s["owner"], "two")
        self.assertEqual(s["ownerSession"], "sessB")

    def test_cross_session_non_claim_write_still_rejected(self):
        s = self.state(owner="session:sessA", bound="sessA")
        with patch.dict(os.environ, _session_env("sessB")):
            with self.assertRaises(Reason) as error:
                mutate("checkpoint", s, dict(owner="session:sessA", next="x"), {"x": s})
        self.assertEqual(reason(error.exception), "stale_owner_or_version")

    def test_claim_bound_run_without_session_still_rejected(self):
        s = self.state(owner="one", bound="sessA")
        with self.assertRaises(Reason) as error:
            mutate("claim", s, dict(owner="one", stopped=True, reconciled=True, new="two"), {"x": s})
        self.assertEqual(reason(error.exception), "stale_owner_or_version")

    def test_claim_with_wrong_explicit_owner_rejected(self):
        s = self.state(owner="session:sessA", bound="sessA")
        with patch.dict(os.environ, _session_env("sessB")):
            with self.assertRaises(Reason) as error:
                mutate("claim", s, dict(owner="session:other", stopped=True,
                                        reconciled=True, new="two"), {"x": s})
        self.assertEqual(reason(error.exception), "stale_owner_or_version")

    def test_claim_with_inflight_attempt_rejected(self):
        s = self.state(owner="session:sessA", bound="sessA")
        s["nodes"]["a"]["attempts"] = [dict(result="unknown")]
        with patch.dict(os.environ, _session_env("sessB")):
            with self.assertRaises(Reason) as error:
                mutate("claim", s, dict(owner="session:sessA", stopped=True,
                                        reconciled=True, new="two"), {"x": s})
        self.assertEqual(reason(error.exception), "inflight_attempt")
        self.assertEqual(s["owner"], "session:sessA")

    def test_claim_requires_stopped_reconciled_and_new_owner(self):
        for changes in (dict(stopped=False), dict(reconciled=False), dict(new="session:sessA")):
            with self.subTest(changes=changes):
                s = self.state(owner="session:sessA", bound="sessA")
                q = dict(owner="session:sessA", stopped=True, reconciled=True, new="two")
                q.update(changes)
                with patch.dict(os.environ, _session_env("sessB")):
                    with self.assertRaises(Reason):
                        mutate("claim", s, q, {"x": s})


class WorkspaceReopenTests(_NoSessionBase):
    def _old_inode_workspace(self):
        current = workspace()
        return dict(path=current["path"], device=4242424242, inode=4242424242), current

    def test_claim_close_archive_allow_same_path_old_inode(self):
        old, current = self._old_inode_workspace()
        # claim (bound session itself, old inode) refreshes workspace
        s = self.state(owner="one", bound="sessA")
        s["workspace"] = dict(old)
        with patch.dict(os.environ, _session_env("sessA")):
            mutate("claim", s, dict(owner="one", stopped=True, reconciled=True, new="two"), {"x": s})
        self.assertEqual(s["workspace"], current)
        # close with old inode + string workspace reopening
        for ws in (dict(old), current["path"]):
            with self.subTest(ws=type(ws).__name__):
                s = self.state(owner="one", bound="sessA")
                s["workspace"] = ws
                with patch.dict(os.environ, _session_env("sessA")):
                    mutate("close", s, dict(owner="one"), {"x": s})
                self.assertEqual(s["status"], "closed")
        # archive with old inode
        s = self.state(owner="one", bound="sessA")
        s["workspace"] = dict(old)
        with patch.dict(os.environ, _session_env("sessA")):
            mutate("archive", s, dict(owner="one"), {"x": s})
        self.assertEqual(s["status"], "archived")

    def test_dispatch_and_intent_still_strict_on_workspace_inode(self):
        old, _current = self._old_inode_workspace()
        for op, extra in (("dispatch", dict(node="a")), ("intent", dict(node="a"))):
            with self.subTest(op=op):
                s = self.state(owner="one", bound="sessA")
                s["workspace"] = dict(old)
                with patch.dict(os.environ, _session_env("sessA")):
                    with self.assertRaises(Reason) as error:
                        mutate(op, s, dict(owner="one", **extra), {"x": s})
                self.assertEqual(reason(error.exception), "workspace_mismatch")

    def test_other_path_still_workspace_mismatch_for_claim_close_archive(self):
        for op, extra in (("claim", dict(stopped=True, reconciled=True, new="two")),
                          ("close", {}), ("archive", {})):
            with self.subTest(op=op):
                s = self.state(owner="one", bound="sessA")
                s["workspace"] = dict(path=str((self.home / "elsewhere").resolve()),
                                      device=4242424242, inode=4242424242)
                with patch.dict(os.environ, _session_env("sessA")):
                    with self.assertRaises(Reason) as error:
                        mutate(op, s, dict(owner="one", **extra), {"x": s})
                self.assertEqual(reason(error.exception), "workspace_mismatch")


class ExpectVersionCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.base_env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                             PATH=str(self.home) + os.pathsep + os.environ["PATH"],
                             CONFLUX_POLICY=str((ROOT / "policy.json").resolve()),
                             CONFLUX_LEDGER=str(self.home / "ledger.jsonl"), **_NO_SESSION)
        self.base_env.pop("CONFLUX_ROUTING", None)

    def cli(self, op, payload, extra=()):
        env = dict(self.base_env, ORCA_AGENT_SESSION_ID="sessA")
        argv = [sys.executable, str(ROOT / "conflux.py"), "v2", op, *extra]
        return subprocess.run(argv, input=json.dumps(payload), text=True, capture_output=True,
                              encoding="utf-8", env=env, cwd=str(ROOT))

    def freeze(self):
        p = self.cli("freeze", _freeze_q(owner=None))
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_expect_version_equal_to_body_version_accepted(self):
        frozen = self.freeze()
        payload = dict(project="p", task="t", run="r", owner="session:sessA",
                       version=frozen["version"], next="review")
        p = self.cli("checkpoint", payload, extra=["--expect-version", str(frozen["version"])])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["version"], frozen["version"] + 1)

    def test_expect_version_different_from_body_version_rejected(self):
        frozen = self.freeze()
        payload = dict(project="p", task="t", run="r", owner="session:sessA",
                       version=frozen["version"], next="review")
        p = self.cli("checkpoint", payload, extra=["--expect-version", str(frozen["version"] + 9)])
        self.assertEqual(p.returncode, 2)
        self.assertIn("invalid_field:version", p.stderr)

    def test_expect_version_without_body_version_still_works(self):
        frozen = self.freeze()
        payload = dict(project="p", task="t", run="r", owner="session:sessA", next="review")
        p = self.cli("checkpoint", payload, extra=["--expect-version", str(frozen["version"])])
        self.assertEqual(p.returncode, 0, p.stderr)


class CheckUnfrozenMessageTests(_NoSessionBase):
    def _write_runs(self, runs):
        from conflux_state import digest, save
        root = self.home / ".local/state/conflux/v2"
        root.mkdir(parents=True, exist_ok=True)
        save(root, root / "runs.json", runs)
        return root

    def _run(self, project, task, run, **kw):
        base = dict(scope=["alice-secret-user", "bob-secret-host", project, task], run=run,
                    workspace=dict(path=workspace()["path"], device=4242424242, inode=4242424242),
                    nodes={"a": dict(acceptance="pending")})
        return dict(base, **kw)

    def test_blocking_runs_listed_without_paths_or_scope_identity(self):
        from conflux_adapter import check_unfrozen
        root = self._write_runs({
            "k1": self._run("projA", "taskB", "runR1"),
            "k2": self._run("projC", "taskD", "runR2"),
            "k3": self._run("projE", "taskF", "runR3", status="closed", closed=True),
        })
        with self.assertRaises(ValueError) as error:
            check_unfrozen(ROOT, root=root)
        message = str(error.exception)
        self.assertIn("active frozen task", message)
        self.assertIn("projA/taskB/runR1", message)
        self.assertIn("projC/taskD/runR2", message)
        self.assertNotIn("projE", message)
        self.assertNotIn("alice-secret-user", message)
        self.assertNotIn("bob-secret-host", message)
        self.assertNotIn(str(ROOT), message)
        self.assertNotIn(str(self.home), message)

    def test_all_passed_runs_do_not_block(self):
        from conflux_adapter import check_unfrozen
        run = self._run("projA", "taskB", "runR1")
        run["nodes"] = {"a": dict(acceptance="passed")}
        root = self._write_runs({"k1": run})
        check_unfrozen(ROOT, root=root)  # must not raise


class SuccessorBudgetTests(_NoSessionBase):
    def _stored(self, run="r"):
        path = self.home / ".local/state/conflux/v2/runs.json"
        data = json.loads(path.read_bytes())["data"]
        return next(s for s in data.values() if s["run"] == run)

    def test_successor_budget_mismatch_names_budget_field(self):
        execute("freeze", _freeze_q(owner="one"))
        successor = _freeze_q(owner="one", run="r2", parentRun="r", parentVersion=1,
                              budget={"p": 21})
        with self.assertRaises(Reason) as error:
            execute("freeze", successor)
        self.assertEqual(reason(error.exception), "invalid_field:budget")
        self.assertNotIn("successor", self._stored("r"))

    def test_successor_coordpool_mismatch_names_coordpool_field(self):
        execute("freeze", _freeze_q(owner="one", coordPool="p"))
        successor = _freeze_q(owner="one", run="r2", parentRun="r", parentVersion=1)
        with self.assertRaises(Reason) as error:
            execute("freeze", successor)
        self.assertEqual(reason(error.exception), "invalid_field:coordPool")

    def test_successor_same_budget_and_coordpool_succeeds(self):
        execute("freeze", _freeze_q(owner="one", coordPool="p"))
        execute("freeze", _freeze_q(owner="one", run="r2", parentRun="r", parentVersion=1,
                                    coordPool="p"))
        self.assertEqual(self._stored("r")["successor"], "r2")


if __name__ == "__main__":
    unittest.main()
