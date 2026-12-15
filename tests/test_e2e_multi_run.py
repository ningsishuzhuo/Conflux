"""Multi-run E2E regression + sustained-429 profile cooldown.

Covered contracts:
- Sequential ``conflux go`` -> ``conflux v2 quick`` (#1) -> ``conflux v2 quick``
  (#2) against one shared ``runs.json``: the L0 dispatch and both L1 freezes
  coexist without clobbering each other, and every quick run auto-dispatches
  exactly its ``make`` node.
- Every zero-arg read-only v2 command (``catalog``/``preflight``/``perf`` from
  ``_ZERO_ARG_OPS`` plus ``schema``) runs bare and leaves ``runs.json``
  byte-identical.
- Sustained HTTP 429 in worker-show progress (>60s span) records a 5-minute
  cooldown for that specific (agent, profile); ``select`` then prefers an
  uncooled sibling profile, and an expired cooldown restores normal order.
- Static guard: no bare ``require(cond)`` (single-argument) calls may exist
  in ``conflux_state.py`` / ``conflux_events.py`` -- new ones included.
"""
import ast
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
from conflux_events import _observe_rate_limit_429, parse_worker_show, pull_sync
from conflux_routing import (
    PROFILE_COOLDOWN_SECONDS,
    RATE_LIMIT_SUSTAINED_SECONDS,
    active_profile_cooldowns,
    select,
)
from conflux_state import _ZERO_ARG_OPS, initial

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
    "    print(json.dumps(dict(ok=True, result=dict(dispatchId=d, state='succeeded',"
    " liveness='exited', body='done ok'))))\n"
    "elif 'inbox' in args:\n"
    "    print(json.dumps(dict(ok=True, result=dict(messages=[]))))\n"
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
        self.work = self.home / "work"
        self.work.mkdir(parents=True)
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
            for agent in ("codex", "dsh", "antigravity", "claude")}), encoding="utf-8")
        self.env = dict(os.environ,
                        HOME=str(self.home), USERPROFILE=str(self.home),
                        PATH=str(self.home) + os.pathsep + os.environ.get("PATH", ""),
                        CONFLUX_POLICY=str(ROOT / "policy.json"),
                        CONFLUX_LEDGER=str(self.home / "ledger.jsonl"),
                        CONFLUX_LAUNCH_RETRY_DELAY="0",
                        CONFLUX_V2_STDIN_TIMEOUT="0",
                        ORCA_AGENT_SESSION_ID="sessA")
        for name in ("CONFLUX_ROUTING", "CONFLUX_CATALOG_CACHE", "CONFLUX_PREFERENCES",
                     "CONFLUX_COORD_HANDLE", "CONFLUX_POOL_MEASUREMENTS",
                     "CONFLUX_COST_CALIBRATE"):
            self.env.pop(name, None)

    def cli(self, argv, inp=""):
        return subprocess.run([sys.executable, str(ROOT / "conflux.py"), *argv],
                              input=inp, text=True, capture_output=True, encoding="utf-8",
                              cwd=str(ROOT), env=self.env)

    def runs_path(self):
        return self.home / ".local/state/conflux/v2/runs.json"

    def stored_runs(self):
        if not self.runs_path().is_file():
            return {}
        return json.loads(self.runs_path().read_bytes())["data"]

    def stored(self, run):
        return next((s for s in self.stored_runs().values() if s.get("run") == run), None)

    def calls(self):
        path = self.home / "calls"
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]

    def starts(self):
        return [c for c in self.calls() if "worker-start" in c]

    def quick(self, run, extra=(), goal="fix the local bug", task="t"):
        return self.cli(["v2", "quick", "--project", "p", "--task", task,
                         "--goal", goal, "--accept", "pytest -q",
                         "--run", run, "--confirmed", *extra], inp="")


class MultiRunSequenceTests(_CliBase):
    def test_go_then_two_quick_runs_share_one_runs_json(self):
        # L0 first: read-only go dispatch before anything is frozen.
        proc = self.cli(["go", "--role", "research", "--spec-stdin",
                         "--cwd", str(self.work)], inp="spec body")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        go_out = json.loads(proc.stdout)
        self.assertEqual(go_out["agent"], "dsh")
        self.assertTrue(go_out["dispatchId"].startswith("ctx-live"))
        self.assertEqual(self.stored_runs(), {})

        # L1 quick #1 freezes and dispatches only its make node.
        proc = self.quick("multi-1")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        out1 = json.loads(proc.stdout)
        self.assertEqual(out1["run"], "multi-1")
        self.assertEqual([d["node"] for d in out1["dispatched"]], ["make"])
        self.assertEqual({s["run"] for s in self.stored_runs().values()}, {"multi-1"})

        # L1 quick #2 on the same runs.json (a second task scope, since a
        # same-scope second freeze is a successor requiring parentRun)
        # leaves run #1 intact.
        proc = self.quick("multi-2", goal="fix the second local bug", task="t2")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        out2 = json.loads(proc.stdout)
        self.assertEqual(out2["run"], "multi-2")
        self.assertEqual([d["node"] for d in out2["dispatched"]], ["make"])

        runs = self.stored_runs()
        self.assertEqual({s["run"] for s in runs.values()}, {"multi-1", "multi-2"})
        self.assertEqual({s["scope"][-1] for s in runs.values()}, {"t", "t2"})
        dispatches = set()
        for run in ("multi-1", "multi-2"):
            s = self.stored(run)
            self.assertIsNotNone(s)
            self.assertEqual(s["ownerSession"], "sessA")
            self.assertEqual(set(s["nodes"]), {"make", "review"})
            make_attempts = s["nodes"]["make"]["attempts"]
            self.assertEqual(len(make_attempts), 1)
            self.assertEqual(make_attempts[0]["action"], "make")
            self.assertEqual(s["nodes"]["review"]["attempts"], [])
            dispatches.add(make_attempts[0]["dispatch"])
        self.assertEqual(len(dispatches), 2)
        # One worker-start per lane step: go + quick #1 + quick #2.
        self.assertEqual(len(self.starts()), 3)


class ZeroArgReadOnlyTests(_CliBase):
    def test_all_zero_arg_read_only_commands_leave_runs_json_unchanged(self):
        proc = self.quick("zero", extra=("--dry-run",))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["dispatched"], [])
        before = self.runs_path().read_bytes()

        for op in sorted(set(_ZERO_ARG_OPS) | {"schema"}):
            with self.subTest(op=op):
                proc = self.cli(["v2", op], inp="")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                json.loads(proc.stdout)
        proc = self.cli(["v2", "schema", "quick"], inp="")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["op"], "quick")

        self.assertEqual(self.runs_path().read_bytes(), before)
        self.assertIsNotNone(self.stored("zero"))


def _card(**kw):
    base = dict(goal="g", inputs="i", output="o", evidence="e", risk="low",
                permission="read", deps=[], role="make", domain="code", difficulty="M")
    return dict(base, **kw)


def _state_with_429_attempt(profile="yunshu", start=1000):
    s = initial(dict(project="p", task="t", run="r", confirmed=True, owner="one",
                     contract="c", nodes={"a": _card()}, decisions=[], next="x",
                     title="d", budget={"p": 100}, qualifications=[]))
    attempt = dict(attempt="a1", dispatch="ctx-429", result="unknown", action="make",
                   target="out", pool="p", reserve=1, start=start, epoch=1,
                   plan=dict(route=dict(agent="claude", profile=profile, model="example")))
    s["nodes"]["a"]["attempts"] = [attempt]
    return s, attempt


class RateLimitCooldownTests(unittest.TestCase):
    def _payload(self, span, state="running"):
        t0 = int(time.time()) - 200
        return dict(ok=True, result=dict(
            dispatchId="ctx-429", state=state, liveness="alive",
            body="HTTP 429 too many requests, retrying",
            progress=[dict(ts=t0, text="HTTP 429 too many requests"),
                      dict(ts=t0 + span, text="HTTP 429 too many requests")]))

    def test_parse_worker_show_reports_sustained_span(self):
        parsed = parse_worker_show(self._payload(91), "ctx-429")
        self.assertTrue(parsed["rateLimited429"])
        self.assertEqual(parsed["rateLimit429Duration"], 91)
        self.assertGreater(parsed["rateLimit429Duration"], RATE_LIMIT_SUSTAINED_SECONDS)
        parsed = parse_worker_show(self._payload(20), "ctx-429")
        self.assertTrue(parsed["rateLimited429"])
        self.assertEqual(parsed["rateLimit429Duration"], 20)

    def test_observe_requires_more_than_threshold_span(self):
        s, a = _state_with_429_attempt()
        card = s["nodes"]["a"]["card"]
        seen = dict(rateLimited429=True)
        self.assertTrue(_observe_rate_limit_429(s, a, seen, 2000, card))
        self.assertEqual(a["rateLimit429Since"], 2000)
        self.assertNotIn("profileCooldowns", s)
        # Exactly at the threshold is not sustained yet.
        self.assertFalse(_observe_rate_limit_429(s, a, seen, 2000 + RATE_LIMIT_SUSTAINED_SECONDS, card))
        self.assertNotIn("profileCooldowns", s)
        # One second past it cools the specific profile for 5 minutes.
        detected = 2000 + RATE_LIMIT_SUSTAINED_SECONDS + 1
        self.assertTrue(_observe_rate_limit_429(s, a, seen, detected, card))
        rec = s["profileCooldowns"]["claude:yunshu"]
        self.assertEqual(rec["until"], detected + PROFILE_COOLDOWN_SECONDS)
        self.assertEqual(rec["reason"], "http_429_sustained")
        self.assertEqual(a["profileCooldownUntil"], rec["until"])
        active = active_profile_cooldowns({"r": s}, now=detected + 1)
        self.assertEqual(active["claude:yunshu"], rec["until"])
        self.assertEqual(active_profile_cooldowns({"r": s}, now=rec["until"] + 1), {})

    def test_pull_sync_cools_profile_without_settling_running_worker(self):
        s, a = _state_with_429_attempt(profile="yunshu", start=int(time.time()) - 120)
        payload = self._payload(91)

        def runner(cmd, capture_output=True, text=True, timeout=15):
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

        self.assertEqual(pull_sync(s, runner=runner), ["ctx-429"])
        self.assertEqual(a["result"], "unknown")
        rec = s["profileCooldowns"]["claude:yunshu"]
        after = int(time.time())
        self.assertGreaterEqual(rec["until"], after + PROFILE_COOLDOWN_SECONDS - 5)
        self.assertLessEqual(rec["until"], after + PROFILE_COOLDOWN_SECONDS)
        self.assertEqual(a["profileCooldownUntil"], rec["until"])

    def test_pull_sync_short_429_span_never_cools(self):
        s, a = _state_with_429_attempt(start=int(time.time()) - 30)
        payload = self._payload(20)

        def runner(cmd, capture_output=True, text=True, timeout=15):
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

        pull_sync(s, runner=runner)
        self.assertEqual(a["result"], "unknown")
        self.assertNotIn("profileCooldowns", s)
        self.assertNotIn("profileCooldownUntil", a)


class SiblingProfileRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        patcher = patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CONFLUX_ROUTING", None)
        os.environ.pop("ORCA_AGENT_SESSION_ID", None)
        os.environ.pop("CONFLUX_COORD_HANDLE", None)
        self.spec = self.home / "spec.txt"
        self.spec.write_text("task", encoding="utf-8")
        self.policy = self.home / "policy.json"
        self.policy.write_text(json.dumps({
            "routes": [
                dict(agent="claude", profile="yunshu", model="example",
                     billing="low_cost", keep_open_default=False, pool="p"),
                dict(agent="claude", profile="beichen", model="example",
                     billing="low_cost", keep_open_default=False, pool="p"),
            ],
            "pools": {"p": {"billing": "low_cost"}},
        }), encoding="utf-8")

    def _cand(self, profile, cost):
        return dict(route=["claude", profile, "example"], pool="p", channel="ch-" + profile,
                    available=True, allowed=True, local=True, tools=[],
                    ability=["make", "code", "M"], permissions=["read", "write"],
                    risks=["low", "medium", "high"], cost=cost, seconds=5, quality=1)

    def _state_q(self, cooled_until=None):
        s = initial(dict(project="p", task="t", run="r", confirmed=True, owner="coord",
                         nodes={"a": _card()}, decisions=[], next="make", title="t",
                         contract="t", budget={"p": 100}, qualifications=[]))
        # yunshu is cheaper, so it wins on cost unless its profile is cooled.
        s["qualifications"] = [self._cand("yunshu", 1), self._cand("beichen", 5)]
        if cooled_until is not None:
            s["profileCooldowns"] = {"claude:yunshu": dict(
                agent="claude", profile="yunshu", until=cooled_until)}
        q = dict(node="a", action="make", target="out", spec=str(self.spec),
                 authorized=True,
                 pools={"p": dict(balance=100, closing=0, expires=FUTURE)})
        return s, q

    def _picked_profile(self, s, q):
        with patch.dict(os.environ, {"CONFLUX_POLICY": str(self.policy)}), \
                patch.object(conflux_routing, "check_channel", return_value=(True, None)), \
                patch.object(conflux_routing, "verify_candidate_catalog",
                             return_value=(True, "example", None)):
            select(s, q, {"x": s})
        return q["plan"]["requested"]["profile"]

    def test_uncooled_cheaper_profile_wins(self):
        s, q = self._state_q()
        self.assertEqual(self._picked_profile(s, q), "yunshu")

    def test_cooled_profile_yields_to_uncooled_sibling(self):
        s, q = self._state_q(cooled_until=int(time.time()) + PROFILE_COOLDOWN_SECONDS)
        self.assertEqual(self._picked_profile(s, q), "beichen")

    def test_expired_cooldown_restores_cheaper_profile(self):
        s, q = self._state_q(cooled_until=int(time.time()) - 1)
        self.assertEqual(self._picked_profile(s, q), "yunshu")


class BareRequireGuardTests(unittest.TestCase):
    def test_no_bare_require_calls_in_state_or_events(self):
        for name in ("conflux_state.py", "conflux_events.py"):
            with self.subTest(name=name):
                tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
                offenders = sorted(
                    node.lineno for node in ast.walk(tree)
                    if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name) and node.func.id == "require"
                    and len(node.args) == 1 and not node.keywords)
                self.assertEqual(offenders, [],
                                 f"{name}: bare require(cond) without a reason code "
                                 f"at lines {offenders}; pass an explicit code")


if __name__ == "__main__":
    unittest.main()
