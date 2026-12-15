"""Phase 2: pull-derived receipts and source-based (N1) accept gate.

Orca worker-show shapes covered here are the ones measured on this host:
concise ``result.{dispatchId,state,liveness}`` and ``--full``
``result.{dispatch.status,worker.state,projection.liveness.verdict}``.
Termination is derived only from state fields, never from body text.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from conflux_events import event, parse_worker_show, pull_sync
from conflux_state import Reason, _V2_SCHEMAS, execute, initial, reason, save

FUTURE = 4000000000


def _card(**kw):
    base = dict(goal="g", inputs="i", output="o", evidence="e", risk="low",
                permission="read", deps=[], role="make", domain="code", difficulty="M")
    return dict(base, **kw)


def _attempt(aid, dispatch, result="done", **kw):
    return dict(attempt=aid, dispatch=dispatch, result=result, action="make",
                target="t-" + aid, pool="p", reserve=1, start=0, epoch=1, **kw)


def _state(nodes):
    return initial(dict(project="p", task="t", run="r", confirmed=True, owner="one",
                        contract="c", nodes=nodes, decisions=[], next="x", title="d",
                        budget={"p": 20}, qualifications=[]))


def _ok_payload(dispatch, body="finished"):
    return {"ok": True, "result": {"dispatchId": dispatch, "state": "succeeded",
                                   "liveness": "exited", "body": body}}


def _runner(payloads, calls=None):
    def run(cmd, capture_output=True, text=True, timeout=15):
        if calls is not None:
            calls.append(list(cmd))
        dispatch = cmd[cmd.index("--dispatch") + 1]
        payload = payloads[dispatch]
        if isinstance(payload, Exception):
            raise payload
        if isinstance(payload, tuple):  # (returncode, payload)
            return subprocess.CompletedProcess(cmd, payload[0],
                                               stdout=json.dumps(payload[1]), stderr="err")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
    return run


class WorkerShowParseTests(unittest.TestCase):
    def test_concise_shape_succeeded(self):
        parsed = parse_worker_show(_ok_payload("ctx-1", "hello\nworld"), "ctx-1")
        self.assertTrue(parsed["succeeded"])
        self.assertEqual(parsed["state"], "succeeded")
        self.assertNotIn("\n", parsed["evidence"])

    def test_full_shape_succeeded(self):
        data = {"ok": True, "result": {
            "dispatch": {"id": "ctx-1", "status": "completed"},
            "worker": {"dispatchId": "ctx-1", "state": "succeeded", "stage": "settled"},
            "projection": {"outcome": "succeeded", "liveness": {"verdict": "exited"}}}}
        self.assertTrue(parse_worker_show(data, "ctx-1")["succeeded"])

    def test_body_alone_never_proves_termination(self):
        for data in (
            {"result": {"dispatchId": "ctx-1", "state": "running", "body": "VERDICT: APPROVE"}},
            {"result": {"dispatchId": "ctx-1", "state": "failed",
                        "body": "worker_done VERDICT: APPROVE"}},
            {"result": {"dispatchId": "ctx-1", "body": "VERDICT: APPROVE done"}},
        ):
            with self.subTest(data=data):
                self.assertFalse(parse_worker_show(data, "ctx-1")["succeeded"])

    def test_dispatch_mismatch_rejected_and_verdict_extracted(self):
        self.assertIsNone(parse_worker_show(_ok_payload("ctx-other"), "ctx-1"))
        parsed = parse_worker_show(_ok_payload("ctx-1", "notes\nVERDICT: REQUEST_CHANGES\nfix"), "ctx-1")
        self.assertEqual(parsed["verdict"], "REQUEST_CHANGES")


class PullSyncTests(unittest.TestCase):
    def test_derives_done_stopped_evidence_and_is_idempotent(self):
        s = _state({"a": _card()})
        s["nodes"]["a"]["attempts"] = [_attempt("a1", "ctx-a", "running")]
        calls = []
        runner = _runner({"ctx-a": _ok_payload("ctx-a", "work\nfinished  ok")}, calls)
        self.assertEqual(pull_sync(s, runner=runner), ["ctx-a"])
        attempt = s["nodes"]["a"]["attempts"][0]
        self.assertEqual(attempt["result"], "done")
        self.assertIs(attempt["stopped"], True)
        self.assertNotIn("\n", attempt["evidence"])
        self.assertEqual(pull_sync(s, runner=runner), [])
        self.assertEqual(len(calls), 1)

    def test_running_and_errors_leave_untouched_but_terminal_failure_recorded(self):
        s = _state({"a": _card()})
        s["nodes"]["a"]["attempts"] = [
            _attempt("a1", "ctx-run", "unknown"),
            _attempt("a2", "ctx-bad", "launching"),
            _attempt("a3", "ctx-err", "unknown"),
            _attempt("a4", "ctx-rc", "running"),
        ]
        runner = _runner({
            "ctx-run": {"result": {"dispatchId": "ctx-run", "state": "running"}},
            "ctx-bad": {"result": {"dispatchId": "ctx-bad", "state": "failed"}},
            "ctx-err": OSError("orca unavailable"),
            "ctx-rc": (3, {"result": {"dispatchId": "ctx-rc", "state": "succeeded"}}),
        })
        self.assertEqual(pull_sync(s, runner=runner), ["ctx-bad"])
        attempts = s["nodes"]["a"]["attempts"]
        self.assertEqual([a["result"] for a in attempts],
                         ["unknown", "failed", "unknown", "running"])
        self.assertIs(attempts[1]["stopped"], True)
        self.assertEqual(attempts[1]["failureState"], "failed")

    def test_attempt_without_dispatch_is_skipped(self):
        s = _state({"a": _card()})
        attempt = _attempt("a1", "ctx-a", "unknown")
        del attempt["dispatch"]
        s["nodes"]["a"]["attempts"] = [attempt]
        calls = []
        self.assertEqual(pull_sync(s, runner=_runner({}, calls)), [])
        self.assertEqual(calls, [])

    def test_review_verdict_recorded_only_on_review_attempt(self):
        s = _state({"a": _card(), "r": _card(role="review")})
        s["nodes"]["a"]["attempts"] = [_attempt("a1", "ctx-a", "unknown")]
        s["nodes"]["r"]["attempts"] = [_attempt("r1", "ctx-r", "unknown")]
        runner = _runner({
            "ctx-a": _ok_payload("ctx-a", "VERDICT: APPROVE from maker body"),
            "ctx-r": _ok_payload("ctx-r", "VERDICT: APPROVE independently"),
        })
        pull_sync(s, runner=runner)
        self.assertNotIn("verdict", s["nodes"]["a"]["attempts"][0])
        self.assertEqual(s["nodes"]["r"]["attempts"][0]["verdict"], "APPROVE")

    def test_manual_receipt_records_review_verdict(self):
        s = _state({"r": _card(role="review")})
        s["nodes"]["r"]["attempts"] = [_attempt("r1", "ctx-r", "unknown")]
        event("receipt", s, dict(node="r", attempt="r1", message="m1", dispatch="ctx-r",
                                 result="done", evidence="VERDICT: APPROVE checked",
                                 stopped=True), {"x": s})
        self.assertEqual(s["nodes"]["r"]["attempts"][0]["verdict"], "APPROVE")


class AcceptSourceTests(unittest.TestCase):
    def _pair(self, review_attempts, target_dispatch="impl-1"):
        s = _state({"a": _card(), "r": _card(role="review")})
        s["nodes"]["a"]["attempts"] = [_attempt("a1", target_dispatch)]
        s["nodes"]["r"]["attempts"] = review_attempts
        return s

    def test_source_approve_allows_accept_without_self_reported_fields(self):
        s = self._pair([_attempt("r1", "rev-1", verdict="APPROVE")])
        event("accept", s, dict(node="a", state="passed", evidence="ok"), {"x": s})
        self.assertEqual(s["nodes"]["a"]["acceptance"], "passed")
        review = s["nodes"]["a"]["reviews"][-1]
        self.assertEqual(review["reviewNode"], "r")
        self.assertEqual(review["reviewDispatch"], "rev-1")
        self.assertEqual(review["review"], "APPROVE")

    def test_explicit_review_node_downstream(self):
        s = _state({"a": _card(), "r": _card(role="review", deps=["a"])})
        s["nodes"]["a"]["attempts"] = [_attempt("a1", "impl-1")]
        s["nodes"]["r"]["attempts"] = [_attempt("r1", "rev-1", verdict="APPROVE")]
        event("accept", s, dict(node="a", state="passed", evidence="ok",
                                reviewNode="r"), {"x": s})
        self.assertEqual(s["nodes"]["a"]["acceptance"], "passed")

    def test_anti_bypass_self_filled_fields_rejected_without_approve(self):
        cases = [
            [_attempt("r1", "rev-1", verdict="REQUEST_CHANGES")],
            [_attempt("r1", "rev-1")],
            [_attempt("r1", "rev-1", "unknown")],
            [],
        ]
        for attempts in cases:
            with self.subTest(attempts=attempts):
                s = self._pair(attempts)
                with self.assertRaises(Reason) as error:
                    event("accept", s, dict(node="a", state="passed", screen=True,
                                            review="APPROVE", independent=True,
                                            evidence="ok"), {"x": s})
                self.assertEqual(reason(error.exception), "accept_review_not_approved")
                self.assertEqual(s["nodes"]["a"]["acceptance"], "pending")

    def test_self_review_dispatch_rejected(self):
        s = self._pair([_attempt("r1", "impl-1", verdict="APPROVE")])
        with self.assertRaises(Reason) as error:
            event("accept", s, dict(node="a", state="passed", evidence="ok"), {"x": s})
        self.assertEqual(reason(error.exception), "reviewer_matches_implementer")

    def test_legacy_without_review_node_keeps_three_field_rule(self):
        s = _state({"a": _card()})
        s["nodes"]["a"]["attempts"] = [_attempt("a1", "impl-1")]
        with self.assertRaises(Reason) as error:
            event("accept", s, dict(node="a", state="passed", evidence="ok"), {"x": s})
        self.assertEqual(reason(error.exception), "accept_screen_required")
        event("accept", s, dict(node="a", state="passed", screen=True, review="APPROVE",
                                independent=True, evidence="ok"), {"x": s})
        self.assertEqual(s["nodes"]["a"]["acceptance"], "passed")

    def test_waived_unchanged_even_when_review_not_approved(self):
        s = self._pair([_attempt("r1", "rev-1", verdict="REQUEST_CHANGES")])
        event("accept", s, dict(node="a", state="waived", evidence="ok",
                                userConfirmed=True), {"x": s})
        self.assertEqual(s["nodes"]["a"]["acceptance"], "waived")

    def test_review_node_itself_uses_legacy_ceremony(self):
        s = _state({"r": _card(role="review")})
        s["nodes"]["r"]["attempts"] = [_attempt("r1", "rev-1")]
        event("accept", s, dict(node="r", state="passed", screen=True, review="APPROVE",
                                independent=True, evidence="ok"), {"x": s})
        self.assertEqual(s["nodes"]["r"]["acceptance"], "passed")

    def test_h1_explicit_non_review_node_rejected(self):
        s = _state({"a": _card(), "r": _card(role="review"), "v": _card(role="verify")})
        s["nodes"]["a"]["attempts"] = [_attempt("a1", "impl-1")]
        s["nodes"]["r"]["attempts"] = [_attempt("r1", "rev-1", verdict="REQUEST_CHANGES")]
        s["nodes"]["v"]["attempts"] = [_attempt("v1", "ver-1", verdict="APPROVE")]
        with self.assertRaises(Reason) as error:
            event("accept", s, dict(node="a", state="passed", evidence="ok",
                                    reviewNode="v"), {"x": s})
        self.assertEqual(reason(error.exception), "invalid_field:reviewNode")
        self.assertEqual(s["nodes"]["a"]["acceptance"], "pending")

    def test_h2_passed_waived_flags_do_not_skip_source_review(self):
        for flag in (dict(waived=True, waiveReason="user accepted risk"),
                     dict(highRiskConfirmed=True, waiveReason="user accepted risk")):
            with self.subTest(flag=flag):
                s = self._pair([_attempt("r1", "rev-1", verdict="REQUEST_CHANGES")])
                payload = dict(node="a", state="passed", screen=True, review="APPROVE",
                               independent=True, evidence="ok", **flag)
                with self.assertRaises(Reason) as error:
                    event("accept", s, payload, {"x": s})
                self.assertEqual(reason(error.exception), "accept_review_not_approved")
                self.assertEqual(s["nodes"]["a"]["acceptance"], "pending")

    def test_h3_any_related_request_changes_vetoes(self):
        def build(arev_verdict, zrev_verdict):
            s = _state({"a": _card(), "arev": _card(role="review"),
                        "zrev": _card(role="review")})
            s["nodes"]["a"]["attempts"] = [_attempt("a1", "impl-1")]
            s["nodes"]["arev"]["attempts"] = [_attempt("ra", "rev-a", verdict=arev_verdict)]
            s["nodes"]["zrev"]["attempts"] = [_attempt("rz", "rev-z", verdict=zrev_verdict)]
            return s

        for extra in (dict(), dict(reviewNode="arev")):
            with self.subTest(extra=extra):
                s = build("APPROVE", "REQUEST_CHANGES")
                with self.assertRaises(Reason) as error:
                    event("accept", s, dict(node="a", state="passed", evidence="ok", **extra),
                          {"x": s})
                self.assertEqual(reason(error.exception), "accept_review_not_approved")
        s = build("APPROVE", "APPROVE")
        event("accept", s, dict(node="a", state="passed", evidence="ok"), {"x": s})
        self.assertEqual(s["nodes"]["a"]["acceptance"], "passed")

    def test_h4_unmatched_review_node_forbids_legacy_fallback(self):
        downstream = _state({"a": _card(), "r": _card(role="review", deps=["a"])})
        downstream["nodes"]["a"]["attempts"] = [_attempt("a1", "impl-1")]
        unrelated = _state({"a": _card(), "x": _card(),
                            "r": _card(role="review", deps=["x"])})
        unrelated["nodes"]["a"]["attempts"] = [_attempt("a1", "impl-1")]
        unrelated["nodes"]["r"]["attempts"] = [_attempt("r1", "rev-1", verdict="APPROVE")]
        for s in (downstream, unrelated):
            with self.subTest(nodes=sorted(s["nodes"])):
                with self.assertRaises(Reason) as error:
                    event("accept", s, dict(node="a", state="passed", screen=True,
                                            review="APPROVE", independent=True,
                                            evidence="ok"), {"x": s})
                self.assertEqual(reason(error.exception), "accept_review_not_approved")
                self.assertEqual(s["nodes"]["a"]["acceptance"], "pending")

    def test_h4_review_self_request_changes_cannot_be_bypassed(self):
        s = _state({"r": _card(role="review")})
        s["nodes"]["r"]["attempts"] = [_attempt("r1", "rev-1", verdict="REQUEST_CHANGES")]
        with self.assertRaises(Reason) as error:
            event("accept", s, dict(node="r", state="passed", screen=True, review="APPROVE",
                                    independent=True, evidence="ok"), {"x": s})
        self.assertEqual(reason(error.exception), "accept_review_not_approved")

    def test_s6_reviewer_attempt_without_dispatch_rejected(self):
        missing = _attempt("r1", "rev-1", verdict="APPROVE")
        del missing["dispatch"]
        for attempts in ([missing], [_attempt("r1", "", verdict="APPROVE")]):
            with self.subTest(attempts=attempts):
                s = self._pair(attempts)
                with self.assertRaises(Reason) as error:
                    event("accept", s, dict(node="a", state="passed", evidence="ok"), {"x": s})
                self.assertEqual(reason(error.exception), "accept_review_not_approved")


class ExecuteSyncTests(unittest.TestCase):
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
        self.key = dict(project="p", task="t", run="r")

    def _freeze(self):
        execute("freeze", dict(self.key, confirmed=True, owner="one", contract="c",
                               nodes={"a": _card(), "r": _card(role="review")},
                               decisions=[], next="x", title="d",
                               budget={"p": 100}, qualifications=[]))

    def _inject(self, dispatch_a="ctx-a1", dispatch_r="ctx-r1"):
        root = self.home / ".local/state/conflux/v2"
        path = root / "runs.json"
        data = json.loads(path.read_bytes())["data"]
        state = next(iter(data.values()))
        state["nodes"]["a"]["attempts"] = [dict(
            attempt="a1", dispatch=dispatch_a, result="unknown", action="make",
            target="ta", pool="p", reserve=1, start=1, epoch=1)]
        state["nodes"]["r"]["attempts"] = [dict(
            attempt="r1", dispatch=dispatch_r, result="unknown", action="review",
            target="tr", pool="p", reserve=1, start=1, epoch=1)]
        save(root, path, data)

    def _stored(self):
        path = self.home / ".local/state/conflux/v2/runs.json"
        return next(iter(json.loads(path.read_bytes())["data"].values()))

    def _fake_run(self, calls):
        def run(cmd, capture_output=True, text=True, timeout=15):
            calls.append(list(cmd))
            dispatch = cmd[cmd.index("--dispatch") + 1]
            body = "VERDICT: APPROVE ok" if "r1" in dispatch else "done work"
            payload = {"ok": True, "result": {"dispatchId": dispatch,
                                              "state": "succeeded", "liveness": "exited",
                                              "body": body}}
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        return run

    def test_progress_sync_derives_receipts_without_auto_accept(self):
        self._freeze()
        self._inject()
        calls = []
        with patch.object(subprocess, "run", self._fake_run(calls)):
            out = execute("progress", dict(self.key, sync=True))
        self.assertIn("已执行", out)
        stored = self._stored()
        self.assertEqual(stored["nodes"]["a"]["attempts"][0]["result"], "done")
        self.assertEqual(stored["nodes"]["r"]["attempts"][0]["verdict"], "APPROVE")
        # Pull never accepts by itself; the sourced accept still needs its own call.
        self.assertEqual(stored["nodes"]["a"]["acceptance"], "pending")
        result = execute("accept", dict(self.key, owner="one", node="a",
                                        state="passed", evidence="ok"))
        self.assertEqual(result["version"], stored["version"] + 1)
        self.assertEqual(self._stored()["nodes"]["a"]["acceptance"], "passed")

    def test_status_without_sync_does_not_pull(self):
        self._freeze()
        self._inject()
        calls = []
        with patch.object(subprocess, "run", self._fake_run(calls)):
            execute("status", dict(self.key))
        self.assertEqual(calls, [])
        self.assertEqual(self._stored()["nodes"]["a"]["attempts"][0]["result"], "unknown")

    def test_progress_default_sync_only_for_ctx_dispatches(self):
        self._freeze()
        self._inject()
        calls = []
        with patch.object(subprocess, "run", self._fake_run(calls)):
            execute("progress", dict(self.key))
        self.assertEqual(len(calls), 2)
        self.assertEqual(self._stored()["nodes"]["a"]["attempts"][0]["result"], "done")

        self._inject(dispatch_a="live-a", dispatch_r="live-r")
        calls.clear()
        with patch.object(subprocess, "run", self._fake_run(calls)):
            execute("progress", dict(self.key))
        self.assertEqual(calls, [])
        self.assertEqual(self._stored()["nodes"]["a"]["attempts"][0]["result"], "unknown")

    def test_sync_writes_fenced_to_owner_session(self):
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessA"}):
            self._freeze()
        self._inject()
        before = self._stored()
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessB"}):
            with patch.object(subprocess, "run", self._fake_run([])):
                out = execute("progress", dict(self.key, sync=True))
            self.assertIn("进度", out)
            with patch.object(subprocess, "run", self._fake_run([])):
                execute("status", dict(self.key, sync=True))
            with self.assertRaises(Reason) as error:
                execute("_next_sync", dict(self.key))
            self.assertEqual(reason(error.exception), "stale_owner_or_version")
        stored = self._stored()
        self.assertEqual(stored["version"], before["version"])
        self.assertEqual(stored["nodes"]["a"]["attempts"][0]["result"], "unknown")
        self.assertEqual(stored["nodes"]["r"]["attempts"][0]["result"], "unknown")
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "sessA"}):
            with patch.object(subprocess, "run", self._fake_run([])):
                execute("progress", dict(self.key, sync=True))
        self.assertEqual(self._stored()["nodes"]["a"]["attempts"][0]["result"], "done")


_FAKE_ORCA_SRC = (
    "import json, pathlib, sys\n"
    "p = pathlib.Path(__file__).parent / 'calls'\n"
    "with p.open('a') as f:\n"
    "    print(json.dumps(sys.argv[1:]), file=f)\n"
    "n = len(p.read_text().splitlines())\n"
    "if len(sys.argv) > 2 and sys.argv[2] == 'worker-show':\n"
    "    d = sys.argv[sys.argv.index('--dispatch') + 1]\n"
    "    print(json.dumps(dict(ok=True, result=dict(dispatchId=d, state='succeeded',"
    " liveness='exited', body='done ok'))))\n"
    "else:\n"
    "    print(json.dumps(dict(ok=True, result=dict(dispatchId='ctx-live' + str(n),"
    " taskId='task-live' + str(n)))))\n"
)


def _fake_orca_exe(path):
    if os.name == "nt":
        script = path.with_suffix(".py")
        script.write_text(_FAKE_ORCA_SRC, encoding="utf-8")
        wrapper = path.with_suffix(".cmd")
        wrapper.write_text(f'@echo off\n"{sys.executable}" "%~dpn0.py" %*\n', encoding="utf-8")
        return wrapper
    path.write_text(f"#!{sys.executable}\n" + _FAKE_ORCA_SRC, encoding="utf-8")
    path.chmod(0o700)
    return path


def _qual(role, agent="codex", pool="x"):
    return dict(route=[agent, "default", "example"], pool=pool, channel="ch" + pool,
                available=True, allowed=True, local=True, tools=[],
                ability=[role, "code", "M"], permissions=["read"], risks=["low"],
                cost=1, seconds=5, quality=1)


class NextAndGoCommandTests(unittest.TestCase):
    """M5: `v2 next` zero-JSON auto-dispatch and L0 `conflux go` (subprocess CLI)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.root = Path(__file__).resolve().parents[1]
        self.work = self.home / "work"
        self.work.mkdir(parents=True)
        _fake_orca_exe(self.home / "orca")
        state = self.home / ".local/state/conflux"
        state.mkdir(parents=True)
        (state / "pool_measurements.json").write_text(json.dumps(
            {"x": dict(balance=100, closing=0, expires=FUTURE, available=True)}),
            encoding="utf-8")
        v2 = state / "v2"
        v2.mkdir(parents=True)
        now = int(time.time())
        (v2 / "catalog_cache.json").write_text(json.dumps({
            f"local:{agent}": dict(agent=agent, environment="local", status="ok", cachedAt=now,
                                   models=[dict(id="example", resolvedModel="example",
                                                efforts=[], effortsKnown=True)])
            for agent in ("codex", "dsh")}), encoding="utf-8")
        self.env = dict(os.environ,
                        HOME=str(self.home), USERPROFILE=str(self.home),
                        PATH=str(self.home) + os.pathsep + os.environ.get("PATH", ""),
                        CONFLUX_POLICY=str(self.root / "policy.json"),
                        CONFLUX_LEDGER=str(self.home / "ledger.jsonl"))
        for name in ("CONFLUX_ROUTING", "CONFLUX_CATALOG_CACHE",
                     "ORCA_AGENT_SESSION_ID", "CONFLUX_COORD_HANDLE"):
            self.env.pop(name, None)

    def cli(self, argv, inp=None, cwd=None, env=None):
        return subprocess.run([sys.executable, str(self.root / "conflux.py"), *argv],
                              input=inp, text=True, capture_output=True, encoding="utf-8",
                              cwd=str(cwd or self.root), env=env or self.env)

    def freeze(self, nodes, quals, cwd=None):
        q = dict(project="p", task="t", run="r", owner="one", confirmed=True, contract="c",
                 nodes=nodes, decisions=[], next="x", title="d", budget={"x": 100},
                 qualifications=quals)
        proc = self.cli(["v2", "freeze"], json.dumps(q), cwd=cwd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def stored(self):
        path = self.home / ".local/state/conflux/v2/runs.json"
        return next(iter(json.loads(path.read_bytes())["data"].values()))

    def calls(self):
        path = self.home / "calls"
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]

    def test_next_dry_run_reports_ready_without_dispatch(self):
        self.freeze({"a": _card(), "b": _card(deps=["a"])}, [_qual("make")])
        proc = self.cli(["v2", "next", "--project", "p", "--task", "t", "--run", "r",
                         "--dry-run"], inp="")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["ready"], ["a"])
        self.assertEqual(out["synced"], [])
        self.assertEqual(out["dispatched"], [])
        self.assertEqual(self.stored()["nodes"]["a"]["attempts"], [])
        self.assertFalse(any("worker-start" in call for call in self.calls()))

    def test_next_zero_json_dispatches_ready_node_and_cleans_spec(self):
        self.freeze({"a": _card()}, [_qual("make")])
        proc = self.cli(["v2", "next", "--project", "p", "--task", "t", "--run", "r"], inp="")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["ready"], ["a"])
        self.assertEqual(len(out["dispatched"]), 1)
        launched = out["dispatched"][0]
        self.assertEqual(launched["node"], "a")
        self.assertEqual(launched["agent"], "codex")
        self.assertTrue(launched["dispatch"].startswith("ctx-live"))
        attempt = self.stored()["nodes"]["a"]["attempts"][-1]
        self.assertEqual(attempt["result"], "unknown")
        self.assertEqual(attempt["action"], "make")
        self.assertEqual(attempt["target"], "r-a-auto")
        state_dir = self.home / ".local/state/conflux/v2"
        self.assertEqual(list(state_dir.glob("next-spec-*")), [])
        starts = [call for call in self.calls() if "worker-start" in call]
        self.assertEqual(len(starts), 1)
        self.assertFalse(any("goal:" in token for token in starts[0]))

    def test_next_spec_stdin_limit(self):
        self.freeze({"a": _card()}, [_qual("make")])
        base = ["v2", "next", "--project", "p", "--task", "t", "--run", "r", "--spec-stdin"]
        proc = self.cli(base, inp="x" * 4097)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("invalid_field:spec", proc.stderr)
        self.assertEqual(self.stored()["nodes"]["a"]["attempts"], [])
        proc = self.cli(base, inp="x" * 4096)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(json.loads(proc.stdout)["dispatched"]), 1)

    def test_next_syncs_ctx_attempt_and_unlocks_receipt_dependent(self):
        nodes = {"a": _card(), "b": _card(role="research", deps=["a"], unlock="receipt")}
        self.freeze(nodes, [_qual("make"), _qual("research", agent="dsh", pool="x")])
        root = self.home / ".local/state/conflux/v2"
        path = root / "runs.json"
        data = json.loads(path.read_bytes())["data"]
        state = next(iter(data.values()))
        state["nodes"]["a"]["attempts"] = [dict(
            attempt="a1", dispatch="ctx-a1", result="unknown", action="make",
            target="ta", pool="x", reserve=1, start=1, epoch=1)]
        save(root, path, data)
        proc = self.cli(["v2", "next", "--project", "p", "--task", "t", "--run", "r",
                         "--dry-run"], inp="")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["synced"], ["ctx-a1"])
        self.assertEqual(out["ready"], ["b"])
        self.assertEqual(self.stored()["nodes"]["a"]["attempts"][0]["result"], "done")

    def test_next_input_json_and_node_gate(self):
        self.freeze({"a": _card(), "b": _card(deps=["a"])}, [_qual("make")])
        payload = self.home / "next.json"
        payload.write_text(json.dumps(dict(project="p", task="t", run="r", dryRun=True)),
                           encoding="utf-8")
        proc = self.cli(["v2", "next", "--input", str(payload)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["ready"], ["a"])
        proc = self.cli(["v2", "next", "--project", "p", "--task", "t", "--run", "r",
                         "--node", "b"], inp="")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("node_not_ready:b", proc.stderr)

    def test_next_sync_fenced_to_freeze_session(self):
        payload = dict(project="p", task="t", run="r", owner="one", confirmed=True,
                       contract="c", nodes={"a": _card()}, decisions=[], next="x",
                       title="d", budget={"x": 100}, qualifications=[_qual("make")])
        env_a = dict(self.env, ORCA_AGENT_SESSION_ID="sessA")
        proc = self.cli(["v2", "freeze"], json.dumps(payload), env=env_a)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        env_b = dict(self.env, ORCA_AGENT_SESSION_ID="sessB")
        proc = self.cli(["v2", "next", "--project", "p", "--task", "t", "--run", "r"],
                        inp="", env=env_b)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("stale_owner_or_version", proc.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.stored()["nodes"]["a"]["attempts"], [])

    def test_go_l0_one_command_dispatches_low_cost_route(self):
        proc = self.cli(["go", "--role", "research", "--spec-stdin", "--cwd", str(self.work)],
                        inp="spec body")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["agent"], "dsh")
        self.assertEqual(out["model"], "example")
        self.assertTrue(out["dispatchId"].startswith("ctx-live"))
        self.assertTrue(out["taskId"].startswith("task-live"))
        calls = self.calls()
        self.assertEqual(len(calls), 1)
        self.assertIn("worker-start", calls[0])
        self.assertIn("dsh", calls[0])
        ledger = (self.home / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(ledger), 1)
        self.assertEqual(json.loads(ledger[0])["agent"], "dsh")

    def test_go_dry_run_selects_without_calling_orca(self):
        proc = self.cli(["go", "--role", "verify", "--spec-stdin", "--cwd", str(self.work),
                         "--dry-run"], inp="spec body")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["agent"], "dsh")
        self.assertIsNone(out["dispatchId"])
        self.assertEqual(self.calls(), [])

    def test_go_rejects_lane_upgrades(self):
        spec = self.work / "spec.txt"
        spec.write_text("read only", encoding="utf-8")
        cases = [
            ["go", "--role", "make", "--spec-stdin", "--cwd", str(self.work)],
            ["go", "--role", "operate", "--spec-stdin", "--cwd", str(self.work)],
            ["go", "--role", "review", "--spec-stdin", "--cwd", str(self.work)],
            ["go", "--role", "coordinate", "--spec-stdin", "--cwd", str(self.work)],
            ["go", "--role", "research", "--spec-file", str(spec), "--write", "--cwd", str(self.work)],
            ["go", "--role", "research", "--spec-file", str(spec), "--external-write", "--cwd", str(self.work)],
            ["go", "--role", "research", "--spec-file", str(spec), "--multi", "--cwd", str(self.work)],
            ["go", "--role", "research", "--spec-file", str(spec), "--resume", "--cwd", str(self.work)],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                proc = self.cli(argv, inp="spec body")
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("lane_upgrade_required", proc.stderr)
        self.assertEqual(self.calls(), [])

    def test_go_readonly_allowed_with_active_frozen_run_warning(self):
        self.freeze({"a": _card()}, [_qual("make")], cwd=self.work)
        proc = self.cli(["go", "--role", "research", "--spec-stdin", "--cwd", str(self.work)],
                        inp="spec body")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("warning=active_frozen_run", proc.stderr)
        self.assertEqual(len(self.calls()), 1)

    def test_go_spec_stdin_over_limit_rejected(self):
        proc = self.cli(["go", "--role", "research", "--spec-stdin", "--cwd", str(self.work)],
                        inp="x" * 4097)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("invalid_field:spec", proc.stderr)
        self.assertEqual(self.calls(), [])

    def test_go_paid_route_requires_authorization(self):
        policy = self.home / "paid-policy.json"
        policy.write_text(json.dumps({"routes": [
            dict(agent="claude", profile="default", model="example",
                 billing="paid", keep_open_default=False)]}), encoding="utf-8")
        cache_path = self.home / ".local/state/conflux/v2/catalog_cache.json"
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        data["local:claude"] = dict(agent="claude", environment="local", status="ok",
                                    cachedAt=int(time.time()),
                                    models=[dict(id="example", resolvedModel="example",
                                                 efforts=[], effortsKnown=True)])
        cache_path.write_text(json.dumps(data), encoding="utf-8")
        env = dict(self.env, CONFLUX_POLICY=str(policy))
        proc = self.cli(["go", "--role", "verify", "--spec-stdin", "--cwd", str(self.work)],
                        inp="spec body", env=env)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("no_eligible_candidate", proc.stderr)
        self.assertEqual(self.calls(), [])
        proc = self.cli(["go", "--role", "verify", "--spec-stdin", "--cwd", str(self.work),
                         "--authorize-paid", "user approved paid route"],
                        inp="spec body", env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["agent"], "claude")


class GoPickRouteTests(unittest.TestCase):
    """S3: `go` routing must use the real token gate and policy-derived trust."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        patcher = patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home)})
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

    def test_antigravity_route_uses_real_token_gate(self):
        from conflux_go import _pick_route
        with tempfile.TemporaryDirectory() as tmp:
            path = self._policy(Path(tmp), [dict(
                agent="antigravity", profile="default", model="example",
                billing="subscription", keep_open_default=False)])
            with patch("conflux_routing.agy_ready", return_value=False):
                self.assertIsNone(_pick_route(path, None, "research", "", ""))
            with patch("conflux_routing.agy_ready", return_value=True):
                picked = _pick_route(path, None, "research", "", "")
            self.assertIsNotNone(picked)
            self.assertEqual(picked[1]["agent"], "antigravity")

    def test_dsh_pool_qualification_derived_from_policy_trust(self):
        from conflux_go import _pick_route
        with tempfile.TemporaryDirectory() as tmp:
            path = self._policy(Path(tmp), [dict(
                agent="dsh", profile="default", model="example",
                billing="subscription", keep_open_default=False)])
            # A non-low_cost policy pool is not trusted, hence unqualified
            # for dsh without an explicit user directive.
            self.assertIsNone(_pick_route(path, None, "research", "", ""))
            picked = _pick_route(path, None, "research", "user asked", "")
            self.assertIsNotNone(picked)
            self.assertEqual(picked[1]["agent"], "dsh")


class SchemaTests(unittest.TestCase):
    def test_accept_review_node_optional_and_sync_optional(self):
        accept = _V2_SCHEMAS["accept"]
        self.assertIn("reviewNode", accept["optional"])
        for field in ("screen", "review", "independent"):
            self.assertIn(field, accept["optional"])
            self.assertNotIn(field, accept["required"])
        self.assertIn("sync", _V2_SCHEMAS["progress"]["optional"])
        self.assertIn("sync", _V2_SCHEMAS["status"]["optional"])
        self.assertIn("next", _V2_SCHEMAS)
        for field in ("node", "spec", "specStdin", "userDirective", "dryRun"):
            self.assertIn(field, _V2_SCHEMAS["next"]["optional"])
        dispatch = _V2_SCHEMAS["dispatch"]
        self.assertIn("paidFields", dispatch)
        for field in ("authorized", "run", "node", "owner", "epoch", "version",
                      "route", "channel", "purpose", "currency", "cap"):
            self.assertIn(field, dispatch["paidFields"])
        self.assertIn("verified[].route", dispatch["description"])


class UserDirectiveAndRejectionDetailTests(NextAndGoCommandTests):
    def _paid_policy_and_catalog(self):
        policy_path = self.home / "policy.json"
        policy_path.write_text(json.dumps({
            "routes": [{
                "agent": "claude", "profile": "beichen",
                "model": "claude-opus-5.5[1m]", "billing": "paid",
                "keep_open_default": False,
            }],
            "pools": {"claude": {"billing": "paid"}},
        }), encoding="utf-8")
        self.env["CONFLUX_POLICY"] = str(policy_path)
        state = self.home / ".local/state/conflux"
        (state / "v2" / "catalog_cache.json").write_text(json.dumps({
            "local:claude": {
                "environment": "local",
                "agent": "claude",
                "status": "ok",
                "cachedAt": int(time.time()),
                "models": [{
                    "id": "claude-opus-5.5[1m]",
                    "resolvedModel": "claude-opus-5.5",
                    "efforts": ["low", "medium", "high"],
                    "chatEfforts": [],
                    "effortsKnown": False,
                }],
            },
        }), encoding="utf-8")
        (state / "pool_measurements.json").write_text(json.dumps({
            "claude": {"balance": 100, "closing": 0, "expires": FUTURE, "currency": "USD"},
        }), encoding="utf-8")

    def _freeze_paid(self, card, cand):
        q = dict(project="p", task="t", run="r1", owner="coord", confirmed=True, contract="c",
                 nodes={"a": card}, decisions=[], next="a", title="d", budget={"claude": 50},
                 qualifications=[cand])
        proc = self.cli(["v2", "freeze"], json.dumps(q), cwd=self.work)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_user_directive_bypasses_paid_fields_and_rejected_detail_logged(self):
        self._paid_policy_and_catalog()
        route = ["claude", "beichen", "claude-opus-5.5[1m]"]
        card = _card(role="make", permission="write", tools=["read"])
        cand = {
            "route": route, "channel": "ch1",
            "allowed": True, "available": True, "local": True,
            "ability": ["make", "code", "M"],
            "tools": ["read"], "permissions": ["read", "write"], "risks": ["low"],
            "pool": "claude", "currency": "USD",
            "cost": 1, "seconds": 5, "quality": 1,
        }
        self._freeze_paid(card, cand)
        spec = self.work / "spec.txt"
        spec.write_text("do work", encoding="utf-8")
        base_q = {
            "project": "p", "task": "t", "run": "r1", "owner": "coord",
            "epoch": 1, "version": 1, "node": "a", "action": "make",
            "target": "out", "spec": str(spec), "authorized": True,
            "pools": {"claude": {"currency": "USD"}},
            "candidates": [cand],
        }
        proc_no_dir = self.cli(["v2", "dispatch"], json.dumps(base_q), cwd=self.work)
        self.assertEqual(proc_no_dir.returncode, 2, proc_no_dir.stderr)
        self.assertIn("rejected=paid:1", proc_no_dir.stderr)
        self.assertIn("rejected_detail=paid.missing_authorized:1", proc_no_dir.stderr)

        with_dir = dict(base_q, userDirective="claude")
        proc_dir = self.cli(["v2", "dispatch"], json.dumps(with_dir), cwd=self.work)
        self.assertEqual(proc_dir.returncode, 0, proc_dir.stdout + proc_dir.stderr)
        stored = self.stored()
        self.assertEqual(stored["nodes"]["a"]["attempts"][-1]["plan"]["route"]["model"], "claude-opus-5.5[1m]")

    def test_catalog_rejection_detail_logged(self):
        self._paid_policy_and_catalog()
        route = ["claude", "beichen", "claude-opus-5.5[1m]"]
        card = _card(role="make", permission="write", route=route, userDirective="claude", tools=["read"])
        cand = {
            "route": route, "channel": "ch1", "effort": "invalid_effort",
            "allowed": True, "available": True, "local": True,
            "ability": ["make", "code", "M"],
            "tools": ["read"], "permissions": ["read", "write"], "risks": ["low"],
            "pool": "claude", "currency": "USD",
            "cost": 1, "seconds": 5, "quality": 1,
        }
        self._freeze_paid(card, cand)
        spec = self.work / "spec.txt"
        spec.write_text("do work", encoding="utf-8")
        proc = self.cli(["v2", "dispatch"], json.dumps({
            "project": "p", "task": "t", "run": "r1", "owner": "coord",
            "epoch": 1, "version": 1, "node": "a", "action": "make",
            "target": "out", "spec": str(spec), "authorized": True,
            "userDirective": "claude", "candidates": [cand],
        }), cwd=self.work)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("rejected=catalog:1", proc.stderr)
        self.assertIn("rejected_detail=catalog.efforts_unknown:1", proc.stderr)


if __name__ == "__main__":
    unittest.main()
