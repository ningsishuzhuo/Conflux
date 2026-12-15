import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
from unittest.mock import patch
from datetime import datetime, timedelta

from test_dispatch import fake_orca
from test_env import isolated_env


CLI = Path(__file__).resolve().parents[1] / "conflux.py"
NOW = "2026-11-26T10:00:00Z"
EDGE = "2026-11-26T05:00:00Z"


class UsageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.env = isolated_env(self.root)
        self.ledger = self.root / "ledger"
        self.policy = self.root / "policy"
        self.policy.write_text(json.dumps({"routes": [
            dict(agent=agent, profile="p", model="m", billing="subscription",
                 keep_open_default=False)
            for agent in ("codex", "antigravity", "dsh", "claude")
        ]}), encoding="utf-8")
        cache = self.root / ".local/state/conflux/v2/catalog_cache.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        cache.write_text(json.dumps({
            f"local:{agent}": dict(agent=agent, environment="local", status="ok", cachedAt=now,
                                   models=[dict(id="m", resolvedModel="m",
                                                efforts=[], effortsKnown=True)])
            for agent in ("codex", "antigravity", "dsh", "claude")
        }), encoding="utf-8")
        self.orca = fake_orca(self.root / "orca", """import json, os, sys
receipt = bytes.fromhex(sys.argv[7]).decode("utf-8")
if json.loads(receipt).get("dispatchId") == "c3" and os.path.isfile("ledger.lock"):
    with open("ledger.lock", "a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
print(receipt, end="")
print("orca stderr", end="", file=sys.stderr)
sys.exit(int(sys.argv[8]))
""")

    def run_cli(self, command, *args):
        return subprocess.run(
            [sys.executable, str(CLI), command, "--ledger", str(self.ledger),
             "--now", NOW, *args], capture_output=True, text=True, env=self.env
        )

    def dispatch(self, agent, dispatch_id="", status=0, *, nested=False):
        receipt = {"dispatchId": dispatch_id}
        if nested:
            receipt = {"result": receipt}
        return self.run_cli(
            "dispatch", "--policy", str(self.policy), "--agent", agent,
            "--profile", "p", "--model", "m", "--cwd", str(self.root),
            "--orca-bin", str(self.orca), "--", json.dumps(receipt).encode("utf-8").hex(), str(status)
        )

    def rows(self):
        return [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines()]

    def usage(self, *args):
        result = self.run_cli("usage", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_preflight_policy_selection_and_errors(self):
        expected = json.loads(self.policy.read_text())["routes"]
        default = self.root / ".config/conflux/policy.json"
        default.parent.mkdir(parents=True)
        default.write_text(self.policy.read_text())
        self.env["HOME"] = str(self.root)
        self.env["USERPROFILE"] = str(self.root)
        self.assertEqual(self.usage("--preflight")["policy_routes"], expected)
        alternate = [{**expected[0], "model": "alternate"}]
        default.write_text(json.dumps({"routes": alternate}))
        self.env["CONFLUX_POLICY"] = str(self.policy)
        self.assertEqual(self.usage("--preflight")["policy_routes"], expected)
        self.assertEqual(self.usage("--preflight", "--policy", str(default))["policy_routes"], alternate)
        for value in ("missing", "bad"):
            path = self.root / value
            if value == "bad": path.write_text("{bad")
            result = self.run_cli("usage", "--preflight", "--policy", str(path))
            self.assertEqual(result.returncode, 2)
            self.assertIn("cannot load policy", result.stderr)
            self.assertEqual(result.stdout, "")

    def test_pending_frictions_counts_content(self):
        path = self.root / "friction.md"
        path.write_text("# Heading\n\n- first\n  second  \n # Other\n", encoding="utf-8")
        self.env["CONFLUX_FRICTION_FILE"] = str(path)
        self.assertEqual(self.usage()["pending_frictions"], 2)

    def test_pending_frictions_omitted_when_empty_or_missing(self):
        path = self.root / "friction.md"
        self.env["CONFLUX_FRICTION_FILE"] = str(path)
        self.assertNotIn("pending_frictions", self.usage())
        path.write_text("# Heading\n  \n", encoding="utf-8")
        self.assertNotIn("pending_frictions", self.usage())

    def test_safety_monitor_continuation_window(self):
        logs = self.root / "logs"
        logs.mkdir()
        path = logs / "acp-server-20261126_040000-1.log"
        for clock, expected in (("04:00:00", 0), ("09:00:00", 2), ("99:00:00", 2)):
            with self.subTest(clock=clock):
                path.write_text(f"I1126 {clock}.000000 42 test.go:1] event\nHTTP 429\nRESOURCE_EXHAUSTED\n", encoding="utf-8")
                result = self.usage("--agy-log-dir", str(logs))
                self.assertEqual(result["agy_safety_monitor"]["rate_limit_429"], expected)

    def test_log_header_and_continuation_truth_table(self):
        logs = self.root / "logs"
        logs.mkdir()
        path = logs / "acp-server-20261126_040000-1.log"
        cases = [
            ("04:00:00", "I1126 xx:00:00.000000 1 file.go:1] damaged\nHTTP 429", 1),
            ("04:00:00", "I1126 xx:00:00.000000 1 file.go:1 damaged\nHTTP 429", 1),
            ("04:00:00", "Ixxxx 16:00:00.000000 1 file.go:1 damaged\nHTTP 429", 1),
            ("04:00:00", "HTTP 429", 0),
            ("04:00:00", "Error: [HTTP 429]", 0),
            ("09:00:00", "HTTP 429", 1),
        ]
        for clock, lines, expected in cases:
            with self.subTest(clock=clock, lines=lines):
                path.write_text(f"I1126 {clock}.000000 1 file.go:1] event\n{lines}\n", encoding="utf-8")
                self.assertEqual(self.usage("--agy-log-dir", str(logs))["agy_safety_monitor"]["rate_limit_429"], expected)

    def test_antigravity_requires_ledger_before_calling_orca(self):
        result = subprocess.run(
            [sys.executable, str(CLI), "dispatch", "--policy", str(self.policy),
             "--agent", "antigravity", "--profile", "p", "--model", "m",
             "--cwd", str(self.root), "--orca-bin", str(self.orca),
             "--", '{"dispatchId": "a1"}', "0"],
            capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("antigravity requires --ledger", result.stderr)
        self.assertNotIn("orca stderr", result.stderr)
        self.assertEqual(result.stdout, "")

    @unittest.skipIf(os.name == "nt" or getattr(os, "geteuid", lambda: 0)() == 0,
                     "requires unprivileged POSIX file permissions")
    def test_ledger_preflight_rejects_unwritable_paths(self):
        for target in ("parent", "lock", "ledger"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as directory:
                parent = Path(directory)
                self.ledger = parent / "ledger"
                path = {"parent": parent, "lock": parent / "ledger.lock",
                        "ledger": self.ledger}[target]
                if target != "parent":
                    path.touch()
                path.chmod(0o555 if target == "parent" else 0o444)
                try:
                    result = self.dispatch("codex", "c3")
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("cannot write ledger:", result.stderr)
                    self.assertNotIn("orca stderr", result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertEqual(self.ledger.exists(), target == "ledger")
                finally:
                    path.chmod(0o700)

    def test_post_dispatch_append_failure_preserves_receipt(self):
        self.orca = fake_orca(self.root / "orca", """import json
from pathlib import Path
assert not Path("ledger").exists()
Path("ledger").mkdir()
print(json.dumps({"dispatchId": "c4"}))
""")
        result = self.dispatch("codex", "c4")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"dispatchId": "c4"})
        self.assertIn("cannot append ledger:", result.stderr)

    def test_window_boundaries_and_duplicate_ids(self):
        rows = [
            (EDGE, "edge"), ("2026-11-26T05:00:00.000001Z", "inside"),
            (NOW, "now"), (NOW, "now"), ("2026-11-26T10:00:01Z", "future"),
        ]
        self.ledger.write_text("".join(json.dumps(dict(ts=ts, dispatch_id=key,
                                                       agent="codex")) + "\n"
                                       for ts, key in rows), encoding="utf-8")
        before = self.ledger.read_bytes()
        self.assertEqual(self.usage(), dict(window_hours=5, codex_calls=2,
                         agy_calls=0, other_calls=0, agy_allowed_next=False,
                         metric_kind="conflux_dispatch_proxy", paid_calls=0, total_dispatches=2,
                         agy_non_cache_tokens=None, codex_non_cache_tokens=None, rate_limit_429=None,
                         token_gate_status="unavailable"))
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertFalse((self.root / "ledger.lock").exists())

    def test_paid_calls_count_unique_dispatches_in_window(self):
        rows = [(EDGE, "edge", "paid"), (NOW, "paid", "paid"),
                (NOW, "paid", "paid"), (NOW, "free", "low_cost"),
                ("2026-11-26T10:00:01Z", "future", "paid")]
        self.ledger.write_text("".join(
            json.dumps(dict(ts=ts, dispatch_id=key, agent="claude", billing=billing)) + "\n"
            for ts, key, billing in rows), encoding="utf-8")
        result = self.usage()
        self.assertEqual((result["paid_calls"], result["total_dispatches"]), (1, 2))

    def test_session_without_brain_and_blank_session(self):
        self.assertNotIn("agy_coordinator", self.usage("--session", "unknown"))
        for value in ("", "  ", "\t"):
            with self.subTest(value=value):
                result = self.run_cli("usage", "--session", value)
                self.assertEqual(result.returncode, 2)
                self.assertIn("--session", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_session_handoff_uses_latest_context_for_selected_id(self):
        first, second = self.root / "cli", self.root / "desktop"
        for directory, session, stamp, context in (
            (first, "long", NOW, 120000),
            (first, "short", NOW, 30),
            (second, "short", "2026-11-26T09:00:00Z", 90000),
        ):
            path = directory / session / ".system_generated/logs/transcript.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(dict(type="PLANNER_RESPONSE", created_at=stamp,
                                            input_tokens=context - 10, cache_read_tokens=10,
                                            output_tokens=2)), encoding="utf-8")
            mtime = 1 if directory == first else 2
            os.utime(path, (mtime, mtime))
        options = ("--agy-brain-dir", str(first), "--agy-brain-dir", str(second))
        for session, context, warns in ((None, None, True), ("long", 120000, True),
                                        ("short", 30, False), ("unknown", 0, False)):
            with self.subTest(session=session):
                selection = () if session is None else ("--session", session)
                response = self.run_cli("usage", *options, *selection)
                self.assertEqual(response.returncode, 0, response.stderr)
                agy = json.loads(response.stdout)["agy_coordinator"]
                self.assertEqual(agy["session_contexts"], {"long": 120000, "short": 30})
                self.assertEqual(agy["non_cache_tokens"], 210006)
                self.assertEqual(agy["max_turn_context_tokens"], 120000)
                self.assertEqual(agy.get("handoff_recommended"), True if warns else None)
                self.assertEqual(agy.get("compact_suggested"), True if session in (None, "long") else None)
                self.assertEqual(len(response.stderr.splitlines()), int(warns))
                if warns:
                    self.assertIn("handoff", response.stderr)
                if session is None:
                    self.assertNotIn("session", agy)
                    self.assertNotIn("session_context_tokens", agy)
                else:
                    self.assertEqual((agy["session"], agy["session_context_tokens"]),
                                     (session, context))

    def test_agy_coordinator_aggregates_latest_context_in_each_session(self):
        brain = self.root / "brain"
        for session, entries in {
            "one": [(NOW, 10), ("2026-11-26T09:00:00Z", 100), (EDGE, 999),
                    ("2026-11-26T10:00:01Z", 999), ("invalid", 999)],
            "two": [(NOW, 20)],
            "inactive": [(EDGE, 999)],
        }.items():
            path = brain / session / ".system_generated/logs/transcript.jsonl"
            path.parent.mkdir(parents=True)
            rows = (dict(type="PLANNER_RESPONSE", created_at=stamp, input_tokens=tokens,
                         cache_read_tokens=2, output_tokens=3) for stamp, tokens in entries)
            path.write_text("{bad json\nnull\n" + "".join(json.dumps(row) + "\n" for row in rows)
                            + json.dumps(dict(type="USER_REQUEST", created_at=NOW,
                                              input_tokens=999)) + "\n", encoding="utf-8")
            os.utime(path, (1, 1))
        self.assertEqual(self.usage("--agy-brain-dir", str(brain))["agy_coordinator"],
                         dict(sessions=2, turns=3, input_tokens=130, cache_read_tokens=6,
                              output_tokens=9, cache_drops=0, same_model_cache_drops=0, model_switch_drops=0, total_tokens=145, max_turn_context_tokens=22,
                              cache_hit_ratio=round(6 / 136, 4), non_cache_tokens=139, session_contexts={"one": 12, "two": 22}))

    def test_agy_usage_merges_resolved_paths_and_warns_at_threshold(self):
        first, second = self.root / "cli", self.root / "desktop"
        paths = [brain / "session/.system_generated/logs/transcript.jsonl"
                 for brain in (first, second)]
        for path in paths:
            path.parent.mkdir(parents=True)
        options = tuple(arg for brain in (first, second, first / ".." / "cli")
                        for arg in ("--agy-brain-dir", str(brain)))
        for context in (79999, 80000, 119999, 120000):
            with self.subTest(context=context):
                for path, tokens in zip(paths, (5, context - 2)):
                    row = dict(type="PLANNER_RESPONSE", created_at=NOW, input_tokens=tokens,
                               cache_read_tokens=2, output_tokens=3)
                    path.write_text(json.dumps(row) + "\n", encoding="utf-8")
                result = self.run_cli("usage", *options)
                self.assertEqual(result.returncode, 0, result.stderr)
                expected = dict(sessions=2, turns=2, input_tokens=context + 3,
                                cache_read_tokens=4, output_tokens=6,
                                cache_drops=0, same_model_cache_drops=0, model_switch_drops=0, total_tokens=context + 13, max_turn_context_tokens=context,
                                cache_hit_ratio=round(4 / (context + 7), 4), non_cache_tokens=context + 9, session_contexts={"session": context})
                if context >= 80000:
                    expected["compact_suggested"] = True
                if context == 120000:
                    expected["handoff_recommended"] = True
                    self.assertEqual(len(result.stderr.splitlines()), 1)
                    self.assertIn("handoff", result.stderr)
                else:
                    self.assertEqual(result.stderr, "")
                self.assertEqual(json.loads(result.stdout)["agy_coordinator"], expected)
                selected = self.run_cli("usage", *options, "--session", "session")
                self.assertEqual(json.loads(selected.stdout)["agy_coordinator"].get("compact_suggested"), True if context >= 80000 else None)
                self.assertEqual(bool(selected.stderr), context >= 120000)

    def test_agy_coordinator_missing_directory_reports_zeros(self):
        self.assertNotIn("agy_coordinator", self.usage())
        self.assertEqual(self.usage("--agy-brain-dir", str(self.root / "missing"))["agy_coordinator"],
                         dict(sessions=0, turns=0, input_tokens=0, cache_read_tokens=0,
                              output_tokens=0, cache_drops=0, same_model_cache_drops=0, model_switch_drops=0, total_tokens=0, max_turn_context_tokens=0,
                              cache_hit_ratio=0.0, non_cache_tokens=0, session_contexts={}))

    def test_cache_drops_use_chronological_session_windows(self):
        brain = self.root / "brain"
        for session, turns in {
            "first": [(4, 15001, 9999), (1, 20000, 0), (2, 15001, 0), (3, 20000, 0),
                      (5, 12500, 12500), (6, 15000, 0), (7, 25000, 0), (8, 15001, 12500), (9, 15001, 0), (10, 25000, 0)],
            "second": [(11, 15001, 0)],
        }.items():
            path = brain / session / ".system_generated/logs/transcript.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text("\n".join(json.dumps(dict(
                type="PLANNER_RESPONSE", created_at=f"2026-11-26T09:00:{second:02}Z",
                input_tokens=inputs, cache_read_tokens=cache, output_tokens=0))
                for second, inputs, cache in turns), encoding="utf-8")
        self.assertEqual(self.usage("--agy-brain-dir", str(brain))["agy_coordinator"]["cache_drops"], 1)

    def test_high_burn_warning_includes_input_and_output(self):
        brain = self.root / "brain"
        path = brain / "session/.system_generated/logs/transcript.jsonl"
        path.parent.mkdir(parents=True)
        for total in (2999999, 3000000):
            path.write_text(json.dumps(dict(type="PLANNER_RESPONSE", created_at=NOW,
                input_tokens=0, cache_read_tokens=0, output_tokens=total)), encoding="utf-8")
            result = self.run_cli("usage", "--agy-brain-dir", str(brain))
            self.assertEqual(result.returncode, 0, result.stderr)
            agy = json.loads(result.stdout)["agy_coordinator"]
            if total == 3000000:
                self.assertIs(agy["high_burn_warning"], True)
                self.assertIn("3000000", result.stderr)
            else:
                self.assertNotIn("high_burn_warning", agy)
                self.assertEqual(result.stderr, "")

    def test_safety_monitor_calls_windows_and_skips(self):
        logs = self.root / "logs"
        logs.mkdir()
        path = logs / "acp-server-20261231_230000-1.log"
        path.write_text("\n".join([
            "I0101 00:10:00.000001 42 llm_monitor.go:758] LLM Monitor severe_internal_risks_agy: Trajectory formatted, length: 123",
            "I0101 00:10:00.000002 42 llm_monitor.go:861] LLM Monitor severe_internal_risks_agy: Calling LLM (model: sonar)",
            "I0101 00:10:01.000001 43 llm_monitor.go:861] LLM Monitor sir_flash_lite: Calling LLM (model: lite)",
            "I0101 00:10:02.000001 44 runner.go:541] Monitor severe_internal_risks_agy SKIPPED",
            "I0101 00:10:03.000001 42 llm_monitor.go:900] LLM Monitor severe_internal_risks_agy: HTTP 429 RESOURCE_EXHAUSTED",
            "I1231 19:00:00.000000 43 llm_monitor.go:861] LLM Monitor sir_flash_lite: Calling LLM (model: lite)",
            "I0101 00:10:00.000001 44 errorreport.go:282] HTTP 429 RESOURCE_EXHAUSTED",
            "malformed",
        ]), encoding="utf-8")
        env = dict(self.env)
        result = subprocess.run([sys.executable, str(CLI), "usage", "--ledger", str(self.ledger),
            "--now", "2027-01-01T00:10:10Z", "--agy-log-dir", str(logs),
            "--agy-log-dir", str(logs / ".." / "logs")], capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["agy_safety_monitor"], dict(
            sir_flash_lite_calls=1, stage3_calls=1, stage3_trajectory_chars=123,
            rate_limit_429=2, safety_monitor_warning=True))
        self.assertEqual(len(result.stderr.splitlines()), 1)

    def test_safety_monitor_warning_threshold_and_empty_directory(self):
        logs = self.root / "logs"
        logs.mkdir()
        path = logs / "acp-server-20261126_090000-1.log"
        for count in (0, 4, 5):
            line = "I1126 10:00:00.000000 42 llm_monitor.go:861] LLM Monitor sonar: Calling LLM (model: sonar)\n"
            path.write_text(line * count, encoding="utf-8")
            env = dict(self.env)
            result = subprocess.run([sys.executable, str(CLI), "usage", "--ledger", str(self.ledger),
                "--now", NOW, "--agy-log-dir", str(logs)], capture_output=True, text=True, env=env)
            monitor = json.loads(result.stdout)["agy_safety_monitor"]
            self.assertEqual(monitor["stage3_calls"], count)
            self.assertEqual(monitor.get("safety_monitor_warning", False), count == 5)
            self.assertEqual(bool(result.stderr), count == 5)

    def test_interleaved_stage3_trajectories(self):
        logs = self.root / "logs"
        logs.mkdir()
        (logs / "acp-server-20261126_090000-1.log").write_text("\n".join([
            "I1126 09:59:00.000001 42 llm_monitor.go:758] LLM Monitor sonar: Trajectory formatted, length: 123",
            "I1126 09:59:00.000002 42 llm_monitor.go:758] LLM Monitor sonar: Trajectory formatted, length: 456",
            "I1126 09:59:00.000003 42 llm_monitor.go:861] LLM Monitor sonar: Calling LLM (model: sonar)",
            "I1126 09:59:00.000004 42 llm_monitor.go:861] LLM Monitor sonar: Calling LLM (model: sonar)",
        ]), encoding="utf-8")
        env = dict(self.env)
        result = subprocess.run([sys.executable, str(CLI), "usage", "--ledger", str(self.ledger),
            "--now", NOW, "--agy-log-dir", str(logs)], capture_output=True, text=True, env=env)
        monitor = json.loads(result.stdout)["agy_safety_monitor"]
        self.assertEqual((monitor["stage3_calls"], monitor["stage3_trajectory_chars"]), (2, 579))

    def test_windows_wrapper_discovers_and_overrides_log_dirs(self):
        from conflux_usage import usage
        default = self.root / ".gemini/antigravity-cli/log"
        default.mkdir(parents=True)
        override = self.root / "override"
        override.mkdir()
        missing = self.root / "missing"
        local = (datetime.fromisoformat(NOW.replace("Z", "+00:00")) - timedelta(minutes=1))
        for directory, count in ((default, 1), (override, 2)):
            (directory / f"acp-server-{local:%Y%m%d}_090000-1.log").write_text(
                f"I{local:%m%d %H:%M:%S}.000000 42 llm_monitor.go:861] LLM Monitor sir_flash_lite: Calling LLM (model: lite)\n" * count, encoding="utf-8")
        for env_override, explicit, expected in ((None, None, 1), (str(override), None, 2),
                                                   (str(override), str(missing), 0)):
            env = dict(self.env)
            env.pop("CONFLUX_AGY_BRAIN_DIR", None)
            if env_override is None:
                env.pop("CONFLUX_AGY_LOG_DIR", None)
            else:
                env["CONFLUX_AGY_LOG_DIR"] = env_override
            args = ["--ledger", str(self.ledger), "--now", NOW]
            if explicit:
                args += ["--agy-log-dir", explicit]
            out = StringIO()
            with patch.dict(os.environ, env, clear=True), redirect_stdout(out), redirect_stderr(StringIO()):
                self.assertEqual(usage(args, windows_wrapper=True), 0)
            self.assertEqual(json.loads(out.getvalue())["agy_safety_monitor"]["sir_flash_lite_calls"], expected)

    def test_cache_drop_model_classification(self):
        brain = self.root / "brain"
        path = brain / "session/.system_generated/logs/transcript.jsonl"
        path.parent.mkdir(parents=True)
        rows = [(25000, 0, "a"), (25000, 0, "b"), (20000, 0, "b"),
                (25000, 0, None), (20000, 0, "a")]
        path.write_text("\n".join(json.dumps(dict(type="PLANNER_RESPONSE",
            created_at=f"2026-11-26T09:00:{i:02}Z", input_tokens=inputs,
            cache_read_tokens=cache, model=model)) for i, (inputs, cache, model) in enumerate(rows)), encoding="utf-8")
        result = self.usage("--agy-brain-dir", str(brain))["agy_coordinator"]
        self.assertEqual(result["model_switch_drops"], 1)
        self.assertEqual(result["same_model_cache_drops"], 2)
        self.assertEqual(result["cache_drops"], 3)

    @unittest.skipIf(os.name == "nt", "POSIX bash wrapper")
    def test_wrapper_log_directory_override_and_explicit_precedence(self):
        auto, explicit = self.root / "auto", self.root / "explicit"
        auto.mkdir()
        explicit.mkdir()
        (auto / "acp-server-20261126_090000-1.log").write_text(
            "I1126 10:00:00.000000 42 llm_monitor.go:861] LLM Monitor sir_flash_lite: Calling LLM (model: lite)\n", encoding="utf-8")
        wrapper = CLI.parent / "bin/conflux"
        env = dict(self.env, CONFLUX_AGY_LOG_DIR=str(auto))
        for extra, expected in (([], 1), (["--agy-log-dir", str(explicit)], 0)):
            result = subprocess.run([str(wrapper), "usage", "--ledger", str(self.ledger),
                "--now", NOW, *extra], capture_output=True, text=True, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["agy_safety_monitor"]["sir_flash_lite_calls"], expected)

    def test_call_counts_do_not_authorize_missing_token_sources(self):
        for agent, key in [("codex", "c1"), ("codex", "c2"), ("codex", "c3"),
                           ("dsh", "d"), ("claude", "cl")]:
            self.assertEqual(self.dispatch(agent, key).returncode, 0)
        result = self.dispatch("antigravity", "a")
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("orca stderr", result.stderr)
        usage = self.usage()
        self.assertFalse(usage["agy_allowed_next"])
        self.assertEqual((usage["agy_calls"], usage["codex_calls"], usage["other_calls"]), (0, 3, 2))

    def test_token_gate_boundaries_apply_to_usage_and_dispatch(self):
        brain, logs, sessions = (self.root / name for name in ("brain", "logs", "sessions"))
        for path in (brain, logs, sessions):
            path.mkdir()
        transcript = brain / "a/.system_generated/logs/transcript.jsonl"
        transcript.parent.mkdir(parents=True)
        counter = sessions / "one.jsonl"
        log = logs / "acp-server-20261126_090000-1.log"
        opts = ("--agy-brain-dir", str(brain), "--agy-log-dir", str(logs),
                "--codex-sessions-dir", str(sessions))
        for agy, codex, limited, allowed in ((30, 50, False, False), (29, 50, False, True),
                                               (0, 0, False, False), (29, 50, True, False)):
            with self.subTest(agy=agy, codex=codex, limited=limited):
                transcript.write_text(json.dumps(dict(type="PLANNER_RESPONSE", created_at=NOW,
                                                       input_tokens=agy, output_tokens=0)), encoding="utf-8")
                counter.write_text(json.dumps(dict(timestamp=NOW, payload=dict(type="token_count",
                    info=dict(total_token_usage=dict(input_tokens=codex, output_tokens=0))))), encoding="utf-8")
                log.write_text("I1126 09:59:00.000000 42 monitor.go:1] LLM Monitor sonar: HTTP 429\n" if limited else "", encoding="utf-8")
                self.assertEqual(self.usage(*opts)["agy_allowed_next"], allowed)
                receipt = json.dumps({"dispatchId": "gate"}).encode().hex()
                result = self.run_cli("dispatch", "--policy", str(self.policy), "--agent", "antigravity",
                    "--profile", "p", "--model", "m", "--cwd", str(self.root),
                    "--orca-bin", str(self.orca), *opts, "--", receipt, "0")
                self.assertEqual(result.returncode, 0 if allowed else 2, result.stderr)

    def test_receipts_and_passthrough(self):
        failed = self.dispatch("codex", "failed", 7)
        self.assertEqual((failed.returncode, failed.stderr), (7, "orca stderr"))
        self.assertEqual(json.loads(failed.stdout), {"dispatchId": "failed"})
        no_id = self.dispatch("codex", "   ")
        self.assertEqual(no_id.returncode, 0)
        self.assertIn("dispatchId", no_id.stderr)
        self.assertFalse(self.ledger.exists())
        self.assertEqual(self.dispatch("codex", "id", nested=True).returncode, 0)
        self.assertEqual(self.dispatch("codex", "id").returncode, 0)
        self.assertEqual(self.rows(), [dict(ts=NOW, dispatch_id="id", agent="codex",
                                           profile="p", model="m", billing="subscription")])

    def test_concurrent_append(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda i: self.dispatch("codex", str(i % 8)),
                                    range(24)))
        self.assertTrue(all(result.returncode == 0 for result in results))
        self.assertCountEqual([row["dispatch_id"] for row in self.rows()],
                              map(str, range(8)))

    def token_evidence(self, rows, earlier=()):
        log = self.root / "codex.jsonl"
        events = [dict(timestamp=ts, type="event_msg", payload=dict(
            type="token_count", info={field: dict(total_tokens=value)}))
            for ts, field, value in rows]
        log.write_text("".join(json.dumps(event) + "\n" for event in [*earlier, *events]), encoding="utf-8")
        return self.usage("--codex-jsonl", str(log), "--codex-jsonl", str(log))[
            "codex_tokens"]

    def test_token_baseline_and_duplicate_counters(self):
        total = "total_token_usage"
        self.assertEqual(self.token_evidence([
            ("2026-11-26T04:59:00Z", total, 90), (EDGE, total, 100),
            (NOW, total, 125), (NOW, total, 125),
            ("2026-11-26T10:00:01Z", total, 140),
        ]), [dict(path=str(self.root / "codex.jsonl"), status="ok", total_tokens=25)])
        self.assertFalse(self.ledger.exists())

    def test_missing_token_baseline(self):
        evidence, = self.token_evidence(
            [(NOW, "total_token_usage", 25)],
            earlier=[dict(timestamp=EDGE, type="session_meta")],
        )
        self.assertEqual(evidence["status"], "missing_baseline")
        self.assertNotIn("total_tokens", evidence)

    def test_token_counter_reset(self):
        evidence, = self.token_evidence([
            (EDGE, "total_token_usage", 100), (NOW, "total_token_usage", 12)
        ])
        self.assertEqual(evidence["status"], "counter_reset")
        self.assertNotIn("total_tokens", evidence)

    def test_explicit_token_increment(self):
        evidence, = self.token_evidence([
            (NOW, "last_token_usage", 12), (NOW, "last_token_usage", 12)
        ])
        self.assertEqual((evidence["status"], evidence["total_tokens"]), ("ok", 12))

    def test_new_session_uses_zero_baseline(self):
        total = "total_token_usage"
        evidence, = self.token_evidence([(NOW, total, 25)])
        self.assertEqual((evidence["status"], evidence["total_tokens"]), ("ok", 25))

    def test_only_antigravity_prechecks_malformed_ledger(self):
        self.ledger.write_text("[]\n", encoding="utf-8")
        for agent in ("codex", "dsh", "claude"):
            result = self.dispatch(agent, agent)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("orca stderr", result.stderr)
        result = self.dispatch("antigravity", "agy")
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("orca stderr", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_damaged_ledger_line_does_not_block_appends(self):
        self.ledger.write_bytes(b'{"dispatch_id":')
        result = self.dispatch("codex", "first")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("skipping damaged ledger line", result.stderr)
        self.assertEqual(self.dispatch("codex", "second").returncode, 0)
        self.assertEqual(self.usage()["codex_calls"], 2)

    def test_invalid_usage_shapes_are_cli_errors(self):
        self.ledger.write_text("[]\n", encoding="utf-8")
        result = self.run_cli("usage")
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("Traceback", result.stderr)
        self.ledger.unlink()
        log = self.root / "codex.jsonl"
        for row in ([], dict(timestamp=NOW, payload=[]),
                    dict(timestamp=NOW, type="token_count", info=[]),
                    dict(timestamp=NOW, type="token_count", total_token_usage=[])):
            with self.subTest(row=row):
                log.write_text(json.dumps(row) + "\n", encoding="utf-8")
                result = self.run_cli("usage", "--codex-jsonl", str(log))
                self.assertEqual(result.returncode, 2)
                self.assertNotIn("Traceback", result.stderr)

    def test_unavailable_observations_keep_usage_json_fail_closed(self):
        from conflux_usage import usage
        brain, logs, sessions = (self.root / name for name in ('brain', 'logs', 'sessions'))
        for path in (brain, logs, sessions): path.mkdir()
        args = ['--ledger', str(self.ledger), '--now', NOW, '--agy-brain-dir', str(brain),
                '--agy-log-dir', str(logs), '--codex-sessions-dir', str(sessions)]
        for target, field in (('agy_coordinator', 'agy_coordinator'),
                              ('agy_safety_monitor', 'agy_safety_monitor')):
            # token_gate computes both AGY scans first and usage reuses them;
            # patch both bindings so the failure surfaces in either path.
            with self.subTest(target=target), patch('conflux_usage.' + target, side_effect=PermissionError('denied')), \
                    patch('conflux_token_gate.' + target, side_effect=PermissionError('denied')):
                out = StringIO()
                with redirect_stdout(out), redirect_stderr(StringIO()):
                    self.assertEqual(usage(args), 0)
                result = json.loads(out.getvalue())
                self.assertIsNone(result[field])
                other = 'agy_safety_monitor' if field == 'agy_coordinator' else 'agy_coordinator'
                self.assertIsInstance(result[other], dict)
                self.assertFalse(result['agy_allowed_next'])
                self.assertEqual(result['token_gate_status'], 'unavailable')
                for key in ('agy_non_cache_tokens', 'codex_non_cache_tokens', 'rate_limit_429'):
                    self.assertIsNone(result[key])

    def test_unreadable_codex_jsonl_is_marked_unavailable(self):
        result = self.usage('--codex-jsonl', str(self.root / 'missing.jsonl'))
        self.assertEqual(result['codex_tokens'][0]['status'], 'unavailable')
        self.assertFalse(result['agy_allowed_next'])

    def test_missing_codex_sessions_preserves_agy_observations(self):
        brain, logs = self.root / 'brain', self.root / 'logs'
        brain.mkdir()
        logs.mkdir()
        result = self.usage('--agy-brain-dir', str(brain), '--agy-log-dir', str(logs),
                            '--codex-sessions-dir', str(self.root / 'missing'))
        self.assertEqual(result['token_gate_status'], 'unavailable')
        self.assertFalse(result['agy_allowed_next'])
        self.assertIsNone(result['codex_non_cache_tokens'])
        self.assertIsInstance(result['agy_coordinator'], dict)
        self.assertIsInstance(result['agy_safety_monitor'], dict)
