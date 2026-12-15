"""V2 易用性回归：catalog 等零必填命令无参运行、重复 freeze 显式错误、
next 派发失败时 failed 项透传 fix 提示。"""
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import conflux_next
from conflux_state import Reason, _fix_hint, _parse_v2_input

ROOT = Path(__file__).resolve().parents[1]


def _card(**kw):
    base = dict(goal="g", inputs="i", output="o", evidence="e", risk="low",
                permission="read", deps=[], role="make", domain="code", difficulty="M")
    return dict(base, **kw)


def _qual(role, agent="codex", pool="x"):
    return dict(route=[agent, "default", "example"], pool=pool, channel="ch" + pool,
                available=True, allowed=True, local=True, tools=[],
                ability=[role, "code", "M"], permissions=["read"], risks=["low"],
                cost=1, seconds=5, quality=1)


class _FakeStdin(io.StringIO):
    def __init__(self, text="", tty=False):
        super().__init__(text)
        self.reads = 0
        self._tty = tty

    def read(self, *args):
        self.reads += 1
        return super().read(*args)

    def isatty(self):
        return self._tty


class ZeroArgCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        cache = self.home / ".local/state/conflux/v2/catalog_cache.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        policy = json.loads((ROOT / "policy.json").read_text(encoding="utf-8"))
        agents = sorted({r["agent"] for r in policy.get("routes", [])})
        cache.write_text(json.dumps({
            f"local:{agent}": dict(
                agent=agent, environment="local", status="ok", cachedAt=now,
                models=[dict(id="example", resolvedModel="example",
                             efforts=[], effortsKnown=True)])
            for agent in agents}), encoding="utf-8")
        self.env = dict(os.environ,
                        HOME=str(self.home), USERPROFILE=str(self.home),
                        CONFLUX_POLICY=str(ROOT / "policy.json"),
                        CONFLUX_LEDGER=str(self.home / "ledger.jsonl"))
        for name in ("CONFLUX_ROUTING", "CONFLUX_CATALOG_CACHE", "CONFLUX_PREFERENCES",
                     "ORCA_AGENT_SESSION_ID", "CONFLUX_COORD_HANDLE"):
            self.env.pop(name, None)

    def cli(self, argv, inp=""):
        return subprocess.run([sys.executable, str(ROOT / "conflux.py"), *argv],
                              input=inp, text=True, capture_output=True,
                              encoding="utf-8", cwd=str(ROOT), env=self.env)

    def test_catalog_preflight_perf_bare_empty_pipe(self):
        for op in ("catalog", "preflight", "perf"):
            with self.subTest(op=op):
                proc = self.cli(["v2", op], inp="")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                json.loads(proc.stdout)

    def test_catalog_explicit_invalid_input_fail_closed(self):
        bad = self.home / "bad.json"
        bad.write_text("{bad", encoding="utf-8")
        for argv, inp in ((["v2", "catalog", "--input", str(bad)], ""),
                          (["v2", "catalog", "--input", "-"], "{bad")):
            with self.subTest(argv=argv):
                proc = self.cli(argv, inp=inp)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("reason=invalid_json", proc.stderr)

    def test_duplicate_freeze_already_frozen_with_fix(self):
        payload = dict(project="p", task="t", run="r", owner="one", confirmed=True,
                       contract="c", nodes={"a": _card()}, decisions=[], next="x",
                       title="d", budget={"x": 100}, qualifications=[_qual("make")])
        first = self.cli(["v2", "freeze"], inp=json.dumps(payload))
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.cli(["v2", "freeze"], inp=json.dumps(payload))
        self.assertEqual(second.returncode, 2, second.stdout + second.stderr)
        self.assertIn("reason=already_frozen", second.stderr)
        self.assertNotIn("reason=invalid_state", second.stderr)
        fix_lines = [line for line in second.stderr.splitlines() if line.startswith("fix=")]
        self.assertTrue(fix_lines, second.stderr)
        self.assertIn("conflux v2 next", fix_lines[0])
        self.assertIn("parentRun", fix_lines[0])
        self.assertIn("parentVersion", fix_lines[0])
        self.assertIn("new run", fix_lines[0])


class ParseV2InputTests(unittest.TestCase):
    def test_zero_arg_tty_and_empty_pipe_default_empty_dict(self):
        tty_stdin = _FakeStdin(tty=True)
        with patch.object(sys, "stdin", tty_stdin):
            self.assertEqual(_parse_v2_input("catalog", None), {})
        self.assertEqual(tty_stdin.reads, 0)
        empty_stdin = _FakeStdin("")
        with patch.object(sys, "stdin", empty_stdin):
            self.assertEqual(_parse_v2_input("catalog", None), {})

    def test_zero_arg_piped_data_honored_and_invalid_fails_closed(self):
        with patch.object(sys, "stdin", _FakeStdin('{"agents": ["codex"]}')):
            self.assertEqual(_parse_v2_input("catalog", None), {"agents": ["codex"]})
        with patch.object(sys, "stdin", _FakeStdin("{bad")):
            with self.assertRaises(Reason) as error:
                _parse_v2_input("catalog", None)
            self.assertEqual(error.exception.code, "invalid_json")

    def test_zero_arg_pipe_timeout_defaults_empty_dict(self):
        read_fd, write_fd = os.pipe()
        stdin = _FakeStdin()
        stdin.fileno = lambda: read_fd
        try:
            start = time.time()
            with patch.object(sys, "stdin", stdin), \
                    patch.dict(os.environ, {"CONFLUX_V2_STDIN_TIMEOUT": "0.2"}):
                self.assertEqual(_parse_v2_input("catalog", None), {})
            self.assertLess(time.time() - start, 3)
            self.assertEqual(stdin.reads, 0)
        finally:
            os.close(read_fd)
            os.close(write_fd)


class NextFailedFixTests(unittest.TestCase):
    def _run_with_failure(self, code):
        state = dict(owner="one", nodes={"a": dict(card=dict(role="make"))})

        def fake_execute(op, request):
            if op == "_next_sync":
                return {"synced": []}
            raise Reason(code)

        with patch.object(conflux_next, "execute", side_effect=fake_execute), \
                patch.object(conflux_next, "_load_run", return_value=state), \
                patch.object(conflux_next, "ready_nodes", return_value=["a"]), \
                patch.object(conflux_next, "_write_spec",
                             return_value="/tmp/conflux-next-spec-test.txt"):
            return conflux_next.run_next(dict(project="p", task="t", run="r"))

    def test_next_dispatch_failure_carries_mapped_fix(self):
        result, rc = self._run_with_failure("no_eligible_candidate")
        self.assertEqual(rc, 1)
        failed = result["failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["node"], "a")
        self.assertEqual(failed[0]["reason"], "no_eligible_candidate")
        self.assertEqual(failed[0]["fix"], _fix_hint("no_eligible_candidate"))
        self.assertTrue(failed[0]["fix"].startswith("fix="))

    def test_next_dispatch_failure_unknown_code_gets_fallback_fix(self):
        result, rc = self._run_with_failure("totally_unknown_code")
        self.assertEqual(rc, 1)
        fix = result["failed"][0]["fix"]
        self.assertTrue(fix.startswith("fix="))
        self.assertIn("conflux v2 next", fix)
        self.assertIn("do not re-freeze", fix)

    def test_next_targets_unique_across_runs(self):
        state = dict(owner="one", nodes={"a": dict(card=dict(role="make"))})
        targets = []

        def fake_execute(op, request):
            if op == "_next_sync":
                return {"synced": []}
            targets.append(request["target"])
            return dict(attempt="a1", dispatch="ctx-x", agent="codex", model="m")

        with patch.object(conflux_next, "execute", side_effect=fake_execute), \
                patch.object(conflux_next, "_load_run", return_value=state), \
                patch.object(conflux_next, "ready_nodes", return_value=["a"]), \
                patch.object(conflux_next, "_write_spec",
                             return_value="/tmp/conflux-next-spec-test.txt"):
            for run in ("r1", "r2"):
                result, rc = conflux_next.run_next(dict(project="p", task="t", run=run))
                self.assertEqual(rc, 0)
        self.assertEqual(targets, ["r1-a-auto", "r2-a-auto"])
        self.assertEqual(len(set(targets)), 2)


if __name__ == "__main__":
    unittest.main()
