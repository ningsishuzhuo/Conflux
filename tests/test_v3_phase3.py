"""Phase 3: L1 ``conflux v2 quick`` lane, launch-layer idempotent retry, buffered verdicts.

Covered contracts:
- quick hard gates: missing ``--confirmed`` -> ``missing_field:confirmed`` with
  zero state writes; external-write/operate/multi/resume/nodes>1 and goals
  naming external writes -> ``lane_upgrade_required`` (exit 2).
- a normal quick run freezes make + independent review (ownerSession-bound,
  real workspace) and auto-dispatches only make; after make finishes, the
  next ``v2 next`` dispatches review, its verdict is pulled (worker-show
  body-less fallback via inbox), and sourced accept passes without
  auto-accept.
- ``launch()``: operate nodes never retry; non-operate transient failures
  retry only after request-show proves absent (via ``--retry-request``),
  adopt the landed dispatchId when completed, and fail closed as
  ``launch_timeout_unknown`` when request-show is unavailable/ambiguous.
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

from conflux_events import pull_sync
from conflux_routing import launch, placement
from conflux_state import Reason, _V2_SCHEMAS, fingerprint, initial, reason, workspace

FUTURE = 4000000000
ROOT = Path(__file__).resolve().parents[1]

_FAKE_ORCA_SRC = (
    "import json, pathlib, sys\n"
    "p = pathlib.Path(__file__).parent / 'calls'\n"
    "args = sys.argv[1:]\n"
    "with p.open('a') as f:\n"
    "    print(json.dumps(args), file=f)\n"
    "lines = p.read_text().splitlines()\n"
    "starts = sum(1 for line in lines if 'worker-start' in line)\n"
    "if 'worker-start' in args:\n"
    "    d = 'ctx-live' + str(starts)\n"
    "    print(json.dumps(dict(ok=True, result=dict(dispatchId=d, taskId='task-' + d))))\n"
    "elif 'worker-show' in args:\n"
    "    d = args[args.index('--dispatch') + 1]\n"
    "    body = 'done, no verdict body' if d == 'ctx-live2' else 'done ok'\n"
    "    print(json.dumps(dict(ok=True, result=dict(dispatchId=d, state='succeeded',"
    " liveness='exited', body=body))))\n"
    "elif 'inbox' in args:\n"
    "    msg = dict(type='worker_done', dispatchId='ctx-live2',"
    " body='reviewed the change\\nVERDICT: APPROVE')\n"
    "    print(json.dumps(dict(ok=True, result=dict(messages=[msg]))))\n"
    "elif 'request-show' in args:\n"
    "    print(json.dumps(dict(ok=True, result=dict(status='absent'))))\n"
    "else:\n"
    "    print(json.dumps(dict(ok=True, result={})))\n"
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


class _CliBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.root = ROOT
        _fake_orca_exe(self.home / "orca")
        state = self.home / ".local/state/conflux"
        state.mkdir(parents=True)
        (state / "pool_measurements.json").write_text(json.dumps({
            pool: dict(balance=100, closing=0, expires=FUTURE, available=True)
            for pool in ("codex", "dsh")}), encoding="utf-8")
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
                        CONFLUX_LEDGER=str(self.home / "ledger.jsonl"),
                        CONFLUX_LAUNCH_RETRY_DELAY="0",
                        ORCA_AGENT_SESSION_ID="sessA")
        for name in ("CONFLUX_ROUTING", "CONFLUX_CATALOG_CACHE", "CONFLUX_COORD_HANDLE"):
            self.env.pop(name, None)

    def cli(self, argv, inp=None, env=None):
        return subprocess.run([sys.executable, str(self.root / "conflux.py"), *argv],
                              input=inp, text=True, capture_output=True, encoding="utf-8",
                              cwd=str(self.root), env=env or self.env)

    def quick(self, run="r", extra=(), goal="fix the local bug", confirmed=True):
        argv = ["v2", "quick", "--project", "p", "--task", "t", "--goal", goal,
                "--accept", "pytest -q", "--run", run, *extra]
        if confirmed:
            argv.append("--confirmed")
        return self.cli(argv, inp="")

    def stored(self, run="r"):
        path = self.home / ".local/state/conflux/v2/runs.json"
        if not path.is_file():
            return None
        data = json.loads(path.read_bytes())["data"]
        return next((s for s in data.values() if s.get("run") == run), None)

    def calls(self):
        path = self.home / "calls"
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]

    def starts(self):
        return [c for c in self.calls() if "worker-start" in c]


class QuickGateTests(_CliBase):
    def test_missing_confirmed_hard_rejected_without_state(self):
        proc = self.quick(confirmed=False)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("missing_field:confirmed", proc.stderr)
        self.assertIsNone(self.stored())
        self.assertEqual(self.calls(), [])

    def test_lane_upgrade_flags_and_goal_rejected(self):
        cases = [
            (("q-ext",), dict(extra=("--external-write",))),
            (("q-op",), dict(extra=("--operate",))),
            (("q-multi",), dict(extra=("--multi",))),
            (("q-resume",), dict(extra=("--resume",))),
            (("q-nodes",), dict(extra=("--nodes", "3"))),
        ]
        for (run,), kw in cases:
            with self.subTest(run=run):
                proc = self.quick(run=run, **kw)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("lane_upgrade_required", proc.stderr)
                self.assertIsNone(self.stored(run))
        proc = self.quick(run="q-goal", goal="deploy to production after local fix")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("lane_upgrade_required", proc.stderr)
        self.assertIsNone(self.stored("q-goal"))
        self.assertEqual(self.calls(), [])

    def test_dry_run_freezes_make_and_independent_review_without_dispatch(self):
        proc = self.quick(extra=("--dry-run",))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertTrue(out["dryRun"])
        self.assertEqual(out["dispatched"], [])
        self.assertEqual(out["nodes"], ["make", "review"])
        s = self.stored()
        self.assertIsNotNone(s)
        self.assertEqual(s["ownerSession"], "sessA")
        self.assertEqual(s["owner"], "session:sessA")
        self.assertEqual(s["workspace"]["path"], str(self.root.resolve()))
        self.assertEqual(s["workspace"]["inode"], self.root.stat().st_ino)
        self.assertEqual(s["workspace"]["device"], self.root.stat().st_dev)
        make, review = s["nodes"]["make"]["card"], s["nodes"]["review"]["card"]
        self.assertEqual((make["role"], make["permission"], make["deps"]), ("make", "write", []))
        self.assertEqual((review["role"], review["permission"], review["deps"]),
                         ("review", "read", ["make"]))
        self.assertEqual(review.get("unlock"), "receipt")
        self.assertIs(review["independent"], True)
        self.assertIn("pytest -q", make["evidence"])
        self.assertEqual(s["nodes"]["make"]["attempts"], [])
        self.assertEqual(s["nodes"]["review"]["attempts"], [])
        self.assertEqual(self.starts(), [])

    def test_json_confirmed_form(self):
        payload = self.home / "quick.json"
        payload.write_text(json.dumps(dict(
            project="p", task="t", run="rj", goal="fix the local bug",
            accept="pytest -q", confirmed=True, dryRun=True)), encoding="utf-8")
        proc = self.cli(["v2", "quick", "--input", str(payload)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["run"], "rj")
        self.assertIsNotNone(self.stored("rj"))


class QuickDispatchTests(_CliBase):
    def test_quick_spec_stdin_dispatches_make(self):
        proc = self.cli(["v2", "quick", "--project", "p", "--task", "t",
                         "--goal", "fix the local bug", "--accept", "pytest -q",
                         "--run", "rsp", "--confirmed", "--spec-stdin"],
                        inp="spec from stdin")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual([d["node"] for d in out["dispatched"]], ["make"])
        self.assertEqual(len(self.starts()), 1)

    def test_quick_dispatches_make_only(self):
        proc = self.quick()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(len(out["dispatched"]), 1)
        launched = out["dispatched"][0]
        self.assertEqual(launched["node"], "make")
        self.assertIn(launched["agent"], ("codex", "dsh"))
        self.assertTrue(launched["dispatch"].startswith("ctx-live"))
        s = self.stored()
        self.assertEqual(s["nodes"]["make"]["attempts"][-1]["action"], "make")
        self.assertEqual(s["nodes"]["review"]["attempts"], [])
        self.assertEqual(len(self.starts()), 1)

    def test_next_does_not_dispatch_review_while_make_in_flight(self):
        proc = self.quick(run="r2")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.starts()), 1)
        # The fake worker-show reports the make dispatch as still running,
        # so the make attempt never settles to done and review stays locked
        # behind its receipt unlock until make finishes.
        flag = self.home / "make-running"
        flag.write_text("1", encoding="utf-8")
        src = _FAKE_ORCA_SRC.replace(
            "d = args[args.index('--dispatch') + 1]",
            "d = args[args.index('--dispatch') + 1]\n"
            "    running = (pathlib.Path(__file__).parent / 'make-running').exists()\n"
            "    if running and d == 'ctx-live1':\n"
            "        print(json.dumps(dict(ok=True, result=dict(dispatchId=d, state='running', liveness='alive', body=''))))\n"
            "        raise SystemExit(0)")
        (self.home / "orca").write_text(f"#!{sys.executable}\n" + src, encoding="utf-8")
        (self.home / "orca").chmod(0o700)
        proc = self.cli(["v2", "next", "--project", "p", "--task", "t", "--run", "r2", "--dry-run"], inp="")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertNotIn("review", out["ready"])
        self.assertEqual(out["dispatched"], [])
        s = self.stored("r2")
        self.assertNotEqual(s["nodes"]["make"]["attempts"][-1]["result"], "done")
        # Once make settles done, the next real v2 next dispatches review.
        flag.unlink()
        proc = self.cli(["v2", "next", "--project", "p", "--task", "t", "--run", "r2"], inp="")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertIn("review", out["ready"])
        self.assertEqual([d["node"] for d in out["dispatched"]], ["review"])
        self.assertEqual(self.stored("r2")["nodes"]["make"]["attempts"][-1]["result"], "done")

    def test_review_after_make_done_inbox_verdict_then_sourced_accept(self):
        proc = self.quick()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # make finishes; the next `v2 next` syncs it and dispatches review.
        proc = self.cli(["v2", "next", "--project", "p", "--task", "t", "--run", "r"], inp="")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual([d["node"] for d in out["dispatched"]], ["review"])
        s = self.stored()
        self.assertEqual(s["nodes"]["make"]["attempts"][-1]["result"], "done")
        # worker-show for the review dispatch carries no verdict body; the
        # progress sync must pull VERDICT from the inbox worker_done row and
        # still not auto-accept make.
        payload = json.dumps(dict(project="p", task="t", run="r", sync=True))
        proc = self.cli(["v2", "progress"], inp=payload)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        s = self.stored()
        review_attempt = s["nodes"]["review"]["attempts"][-1]
        self.assertEqual(review_attempt["result"], "done")
        self.assertEqual(review_attempt["verdict"], "APPROVE")
        self.assertNotIn("verdict", s["nodes"]["make"]["attempts"][-1])
        self.assertEqual(s["nodes"]["make"]["acceptance"], "pending")
        # Sourced (N1) accept now passes with only evidence.
        payload = json.dumps(dict(project="p", task="t", run="r", node="make",
                                  state="passed", evidence="pytest passed"))
        proc = self.cli(["v2", "accept"], inp=payload)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.stored()["nodes"]["make"]["acceptance"], "passed")


class _LaunchFake:
    """Scripted subprocess.run stand-in for launch() idempotency tests."""

    def __init__(self, starts, show):
        self.starts = list(starts)      # ("timeout",) | ("rc", code, out, err) | ("ok", dispatch)
        self.show = show                # ("timeout",) | ("rc", code, payload)
        self.worker_calls = []
        self.show_calls = []

    def __call__(self, cmd, **kw):
        if "request-show" in cmd:
            self.show_calls.append(list(cmd))
            if self.show[0] == "timeout":
                raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
            _tag, code, payload = self.show
            return subprocess.CompletedProcess(
                cmd, code, stdout=json.dumps(payload).encode(), stderr=b"")
        self.worker_calls.append(list(cmd))
        step = self.starts.pop(0) if self.starts else ("ok", "ctx-extra")
        if step[0] == "timeout":
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        if step[0] == "rc":
            _tag, code, err = step
            return subprocess.CompletedProcess(cmd, code, stdout=b"", stderr=err.encode())
        payload = {"ok": True, "result": {"dispatchId": step[1]}}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload).encode(), stderr=b"")


class LaunchRetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        patcher = patch.dict(os.environ, {
            "CONFLUX_LAUNCH_RETRY_DELAY": "0",
            "CONFLUX_LEDGER": str(self.home / "ledger.jsonl")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.spec = self.home / "spec.txt"
        self.spec.write_text("spec body\n", encoding="utf-8")

    def _q(self, action="make", plan_role=None):
        ws = workspace()
        plan = dict(
            route=dict(agent="codex", profile="default", model="example",
                       billing="subscription", keep_open_default=False),
            specHash=fingerprint(str(self.spec), spec=True),
            placement=placement(ws, "current", None), worktree="current",
            workspace=ws, title="t", environment="local")
        if plan_role:
            plan["role"] = plan_role
        return dict(plan=plan, spec=str(self.spec), node="make", attempt="a1",
                    action=action, expires=int(time.time()) + 3600)

    def _launch(self, fake, q=None):
        with patch.object(subprocess, "run", fake):
            return launch(q or self._q())

    def test_operate_timeout_never_retries(self):
        fake = _LaunchFake([("timeout",)], ("rc", 0, {"result": {"status": "absent"}}))
        with self.assertRaises(Reason) as error:
            self._launch(fake, self._q(action="operate"))
        self.assertEqual(reason(error.exception), "launch_timeout_unknown")
        self.assertEqual(len(fake.worker_calls), 1)
        self.assertEqual(fake.show_calls, [])

    def test_operate_transient_502_never_retries(self):
        for q in (self._q(action="operate"), self._q(action="make", plan_role="operate")):
            with self.subTest(q_action=q["action"], plan_role=q["plan"].get("role")):
                fake = _LaunchFake([("rc", 1, "502 Bad Gateway")] * 3,
                                   ("rc", 0, {"result": {"status": "absent"}}))
                with self.assertRaises(Reason) as error:
                    self._launch(fake, q)
                self.assertEqual(reason(error.exception), "orca_exit_1")
                self.assertEqual(len(fake.worker_calls), 1)
                self.assertEqual(fake.show_calls, [])

    def test_operate_card_with_free_action_publish_never_retries(self):
        # A frozen card with role=operate plus a hand-written action label
        # ("publish") is still an external write: select() records the card
        # role in plan.role, so launch() must never replay it.
        q = self._q(action="publish", plan_role="operate")
        for starts, show, code in (
            ([("rc", 1, "502 Bad Gateway")] * 3, ("rc", 0, {"result": {"status": "absent"}}), "orca_exit_1"),
            ([("timeout",)], ("rc", 0, {"result": {"status": "absent"}}), "launch_timeout_unknown"),
        ):
            with self.subTest(code=code):
                fake = _LaunchFake(starts, show)
                with self.assertRaises(Reason) as error:
                    self._launch(fake, q)
                self.assertEqual(reason(error.exception), code)
                self.assertEqual(len(fake.worker_calls), 1)
                self.assertEqual(fake.show_calls, [])
                self.assertNotIn("--retry-request", fake.worker_calls[0])

    def test_timeout_completed_reuses_landed_dispatch(self):
        fake = _LaunchFake([("timeout",)],
                           ("rc", 0, {"ok": True, "result": {"status": "completed",
                                                             "dispatchId": "ctx-landed"}}))
        self.assertEqual(self._launch(fake), "ctx-landed")
        self.assertEqual(len(fake.worker_calls), 1)
        self.assertEqual(len(fake.show_calls), 1)
        show = fake.show_calls[0]
        self.assertIn("--request", show)
        self.assertIn("--environment", show)
        self.assertIn("local", show)

    def test_timeout_absent_retries_via_retry_request(self):
        fake = _LaunchFake([("timeout",), ("ok", "ctx-2")],
                           ("rc", 0, {"ok": True, "result": {"status": "absent"}}))
        q = self._q()
        self.assertEqual(self._launch(fake, q), "ctx-2")
        self.assertEqual(len(fake.worker_calls), 2)
        self.assertEqual(len(fake.show_calls), 1)
        second = fake.worker_calls[1]
        self.assertIn("--retry-request", second)
        self.assertEqual(second[second.index("--retry-request") + 1], q["launchRequestId"])
        self.assertNotIn("--retry-request", fake.worker_calls[0])

    def test_502_absent_then_success(self):
        fake = _LaunchFake([("rc", 1, "502 Bad Gateway"), ("ok", "ctx-3")],
                           ("rc", 0, {"ok": True, "result": {"status": "absent"}}))
        self.assertEqual(self._launch(fake), "ctx-3")
        self.assertEqual(len(fake.worker_calls), 2)
        self.assertEqual(len(fake.show_calls), 1)

    def test_request_show_failure_no_blind_retry(self):
        for show in (("rc", 1, {"ok": False}), ("timeout",)):
            with self.subTest(show=show[0]):
                fake = _LaunchFake([("timeout",), ("ok", "ctx-nope")], show)
                with self.assertRaises(Reason) as error:
                    self._launch(fake)
                self.assertEqual(reason(error.exception), "launch_timeout_unknown")
                self.assertEqual(len(fake.worker_calls), 1)

    def test_request_show_pending_no_blind_retry(self):
        fake = _LaunchFake([("timeout",), ("ok", "ctx-nope")],
                           ("rc", 0, {"ok": True, "result": {"status": "pending"}}))
        with self.assertRaises(Reason) as error:
            self._launch(fake)
        self.assertEqual(reason(error.exception), "launch_timeout_unknown")
        self.assertEqual(len(fake.worker_calls), 1)

    def test_retry_exhaustion_is_bounded(self):
        fake = _LaunchFake([("timeout",)] * 5,
                           ("rc", 0, {"ok": True, "result": {"status": "absent"}}))
        with self.assertRaises(Reason) as error:
            self._launch(fake)
        self.assertEqual(reason(error.exception), "launch_timeout_unknown")
        self.assertEqual(len(fake.worker_calls), 3)  # initial + at most 2 retries


def _card(**kw):
    base = dict(goal="g", inputs="i", output="o", evidence="e", risk="low",
                permission="read", deps=[], role="make", domain="code", difficulty="M")
    return dict(base, **kw)


def _state(nodes):
    return initial(dict(project="p", task="t", run="r", confirmed=True, owner="one",
                        contract="c", nodes=nodes, decisions=[], next="x", title="d",
                        budget={"p": 20}, qualifications=[]))


def _attempt(aid, dispatch, result="unknown", **kw):
    return dict(attempt=aid, dispatch=dispatch, result=result, action="make",
                target="t-" + aid, pool="p", reserve=1, start=0, epoch=1, **kw)


class PullSyncInboxTests(unittest.TestCase):
    def _runner(self, inbox_payload, calls):
        def run(cmd, capture_output=True, text=True, timeout=15):
            calls.append(list(cmd))
            if "inbox" in cmd:
                if isinstance(inbox_payload, Exception):
                    raise inbox_payload
                if isinstance(inbox_payload, tuple):
                    return subprocess.CompletedProcess(
                        cmd, inbox_payload[0],
                        stdout=json.dumps(inbox_payload[1]), stderr="")
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps(inbox_payload), stderr="")
            dispatch = cmd[cmd.index("--dispatch") + 1]
            payload = {"ok": True, "result": {"dispatchId": dispatch, "state": "succeeded",
                                              "liveness": "exited", "body": "done ok"}}
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        return run

    def _pair(self):
        s = _state({"a": _card(), "r": _card(role="review")})
        s["nodes"]["a"]["attempts"] = [_attempt("a1", "ctx-a")]
        s["nodes"]["r"]["attempts"] = [_attempt("r1", "ctx-r")]
        return s

    def test_review_verdict_from_inbox_when_worker_show_bodyless(self):
        s = self._pair()
        calls = []
        inbox = {"ok": True, "result": {"messages": [
            dict(type="worker_done", dispatchId="ctx-a", body="VERDICT: REQUEST_CHANGES maker"),
            dict(type="worker_done", dispatchId="ctx-r", body="looks good\nVERDICT: APPROVE"),
        ]}}
        self.assertEqual(pull_sync(s, runner=self._runner(inbox, calls)), ["ctx-a", "ctx-r"])
        self.assertEqual(s["nodes"]["r"]["attempts"][0]["verdict"], "APPROVE")
        self.assertEqual(s["nodes"]["r"]["attempts"][0]["verdictSource"], "orca-inbox")
        self.assertNotIn("verdict", s["nodes"]["a"]["attempts"][0])
        self.assertEqual(s["nodes"]["a"]["acceptance"], "pending")
        inbox_calls = [c for c in calls if "inbox" in c]
        self.assertEqual(len(inbox_calls), 1)
        self.assertIn("--environment", inbox_calls[0])
        self.assertIn("local", inbox_calls[0])

    def test_inbox_failure_degrades_safely_without_verdict(self):
        s = self._pair()
        calls = []
        pull_sync(s, runner=self._runner(OSError("orca down"), calls))
        attempt = s["nodes"]["r"]["attempts"][0]
        self.assertEqual(attempt["result"], "done")
        self.assertNotIn("verdict", attempt)

    def test_inbox_other_dispatch_verdict_ignored(self):
        s = self._pair()
        calls = []
        inbox = {"ok": True, "result": {"messages": [
            dict(type="worker_done", dispatchId="ctx-other", body="VERDICT: APPROVE")]}}
        pull_sync(s, runner=self._runner(inbox, calls))
        self.assertNotIn("verdict", s["nodes"]["r"]["attempts"][0])


class LineGateTests(unittest.TestCase):
    def test_repository_line_limits_hold(self):
        limits = (
            ("conflux.py", 200), ("conflux_policy.py", 50), ("conflux_handoff.py", 90),
            ("conflux_usage.py", 150), ("conflux_safety_monitor.py", 150),
            ("conflux_token_gate.py", 150), ("conflux_wait.py", 150),
        )
        for name, limit in limits:
            with self.subTest(name=name):
                lines = (ROOT / name).read_text(encoding="utf-8").splitlines()
                self.assertLessEqual(sum(
                    bool(line.strip()) and not line.lstrip().startswith("#")
                    for line in lines), limit)
        quick = (ROOT / "conflux_quick.py").read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(sum(bool(line.strip()) and not line.lstrip().startswith("#")
                                 for line in quick), 250)

    def test_quick_schema_declares_confirmation_gate(self):
        entry = _V2_SCHEMAS["quick"]
        for field in ("project", "task", "goal", "accept", "confirmed"):
            self.assertIn(field, entry["required"])


if __name__ == "__main__":
    unittest.main()
