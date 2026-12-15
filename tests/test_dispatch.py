import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import tempfile
import time
import unittest


CLI = Path(__file__).resolve().parents[1] / "conflux.py"


def fake_orca(path, source):
    if os.name == "nt":
        script = path.with_suffix(".py")
        script.write_text(source, encoding="utf-8")
        wrapper = path.with_suffix(".cmd")
        wrapper.write_text(f'@echo off\n"{sys.executable}" "%~dpn0.py" %*\n',
                           encoding="utf-8")
        return wrapper
    path.write_text(f"#!{sys.executable}\n" + source, encoding="utf-8")
    path.chmod(0o700)
    return path


class DispatchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.policy = self.root / "policy.json"
        self.calls = self.root / "calls.json"
        self.stub = self.root / "orca"
        self.routes = [
            dict(agent=agent, profile="default", model="example",
                 billing=billing, keep_open_default=keep)
            for agent, billing, keep in [
                ("codex", "subscription", False),
                ("dsh", "low_cost", True),
                ("claude", "paid", False),
            ]
        ]
        self.write_policy()
        self.write_stub()
        self.catalog = self.root / "catalog.json"
        now = int(time.time())
        self.catalog.write_text(json.dumps({
            f"local:{agent}": dict(agent=agent, environment="local", status="ok", cachedAt=now,
                                   models=[dict(id=model, resolvedModel=model,
                                                efforts=[], effortsKnown=True)
                                           for model in ("example", "default", "opus-pro")])
            for agent in ("codex", "dsh", "claude", "antigravity")
        }), encoding="utf-8")

    def env(self):
        return dict(os.environ, HOME=str(self.root.resolve()),
                    USERPROFILE=str(self.root.resolve()),
                    CONFLUX_CATALOG_CACHE=str(self.catalog))

    def write_policy(self):
        self.policy.write_text(json.dumps({"routes": self.routes}), encoding="utf-8")

    def write_stub(self, status=0):
        self.stub = fake_orca(self.stub,
            "import json, os, pathlib, sys\n"
            f"pathlib.Path({str(self.calls)!r}).write_text("
            "json.dumps([os.getcwd(), sys.argv[1:]]), encoding='utf-8')\n"
            "print('{\"dispatchId\":\"d1\",\"requestId\":\"r1\"}')\n"
            "print('orca stderr', file=sys.stderr)\n"
            f"sys.exit({status})\n"
        )

    def dispatch(self, agent="codex", *, model="example", cwd=None, options=(), native=()):
        return subprocess.run(
            [sys.executable, str(CLI), "dispatch", "--policy", str(self.policy),
             "--agent", agent, "--profile", "default", "--model", model,
             "--cwd", str(cwd or self.root), "--orca-bin", str(self.stub),
             *options, "--", *native],
            capture_output=True, text=True, env=self.env(),
        )

    def assert_called(self, agent, *native):
        cwd, argv = json.loads(self.calls.read_text(encoding="utf-8"))
        self.assertEqual(Path(cwd).resolve(), self.root.resolve())
        self.assertEqual(argv, [
            "orchestration", "worker-start", "--agent", agent, "--model",
            "example", *native,
        ])

    def assert_rejected(self, result):
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("usage:", result.stderr)
        self.assertFalse(self.calls.exists())

    def test_subscription_preserves_native_order_and_values(self):
        native = ("--spec", "two words", "--json", "--timeout-ms=500")
        result = self.dispatch(native=native)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_called("codex", *native)

    def test_default_model_follows_client(self):
        self.assert_rejected(self.dispatch(model="default"))
        self.routes.append(dict(self.routes[0], model="default"))
        self.write_policy()
        self.assert_rejected(self.dispatch(model="default", native=("--model=example",)))
        result = self.dispatch(model="default", native=("--json",))
        self.assertEqual(result.returncode, 0, result.stderr)
        _, argv = json.loads(self.calls.read_text(encoding="utf-8"))
        self.assertEqual(argv, ["orchestration", "worker-start", "--agent", "codex", "--json"])

    def test_low_cost_adds_keep_open_only_when_absent(self):
        for native in [("--json",), ("--keep-open", "--json")]:
            with self.subTest(native=native):
                result = self.dispatch("dsh", native=native)
                self.assertEqual(result.returncode, 0, result.stderr)
                expected = native if "--keep-open" in native else (*native, "--keep-open")
                self.assert_called("dsh", *expected)

    def test_paid_requires_nonblank_authorization(self):
        self.assert_rejected(self.dispatch("claude"))
        self.assert_rejected(self.dispatch("claude", options=("--authorize-paid", " ")))
        result = self.dispatch("claude", options=("--authorize-paid", "review"), native=("--json",))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_called("claude", "--json")

    def test_invalid_route_directory_and_overrides_are_rejected(self):
        self.assert_rejected(self.dispatch("unknown"))
        self.assert_rejected(self.dispatch(cwd=self.root / "missing"))
        for flag in ("agent", "profile", "model", "cwd"):
            for native in [(f"--{flag}", "other"), (f"--{flag}=other",)]:
                with self.subTest(native=native):
                    self.assert_rejected(self.dispatch(native=native))

    def test_invalid_policy_is_rejected(self):
        good = self.routes[0]
        for invalid in [good, dict(good, extra=True), dict(good, billing="free"),
                        dict(good, keep_open_default=1), dict(good, model=5)]:
            with self.subTest(route=invalid):
                self.routes.append(invalid)
                self.write_policy()
                self.assert_rejected(self.dispatch())
                self.routes.pop()

    def test_orca_failure_preserves_exit_code_and_output(self):
        self.write_stub(7)
        result = self.dispatch()
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout, '{"dispatchId":"d1","requestId":"r1"}\n')
        self.assertEqual(result.stderr, "orca stderr\n")

    def test_sender_hint_only_for_unanchored_failures(self):
        marker = "no_active_sender_terminal"
        for status, native, stream in ((7, (), "stderr"), (7, (), "stdout"),
                                       (7, ("--from", "anchor"), "stderr"),
                                       (7, ("--from=anchor",), "stderr"), (0, (), "stderr")):
            with self.subTest(status=status, native=native, stream=stream):
                self.stub = fake_orca(self.stub,
                    f"import sys\nprint({marker!r}, file=sys.{stream})\nsys.exit({status})\n")
                result = self.dispatch(native=native)
                self.assertEqual(result.returncode, status)
                self.assertEqual(result.stdout, marker + "\n" if stream == "stdout" else "")
                original = marker + "\n" if stream == "stderr" else ""
                if status and not native:
                    self.assertTrue(result.stderr.startswith(original))
                    self.assertIn("orca terminal create --worktree path:<dir>", result.stderr)
                    self.assertIn("--from <handle>", result.stderr)
                    self.assertEqual(len(result.stderr[len(original):].splitlines()), 1)
                else:
                    self.assertEqual(result.stderr, original)

    @unittest.skipIf(os.name == "nt", "Windows selectors do not support subprocess pipes")
    def test_unanchored_dispatch_relays_both_streams_before_exit(self):
        release = self.root / "release"
        self.stub = fake_orca(self.stub,
            "from pathlib import Path\nimport sys, time\n"
            "print('stdout ready', flush=True)\n"
            "print('stderr ready', file=sys.stderr, flush=True)\n"
            "deadline = time.monotonic() + 10\n"
            f"while not Path({str(release)!r}).exists():\n"
            "    if time.monotonic() >= deadline:\n        sys.exit(8)\n"
            "    time.sleep(0.01)\n")
        command = [sys.executable, str(CLI), "dispatch", "--policy", str(self.policy),
                   "--agent", "codex", "--profile", "default", "--model", "example",
                   "--cwd", str(self.root), "--orca-bin", str(self.stub), "--"]
        with subprocess.Popen(command, env=self.env(),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ, b"stdout ready\n")
                    selector.register(process.stderr, selectors.EVENT_READ, b"stderr ready\n")
                    while selector.get_map():
                        ready = selector.select(timeout=5)
                        self.assertTrue(ready, "Orca output must arrive before the child can exit")
                        for key, _ in ready:
                            self.assertEqual(key.fileobj.readline(), key.data)
                            selector.unregister(key.fileobj)
                self.assertIsNone(process.poll())
            finally:
                release.touch()
            self.assertEqual(process.communicate(timeout=5), (b"", b""))
            self.assertEqual(process.returncode, 0)

    @unittest.skipIf(os.name == "nt", "requires POSIX signals and pipe selectors")
    def test_wrapper_sigint_stops_unanchored_dispatch_and_reaps_child(self):
        self.stub = fake_orca(self.stub,
            "import os, time\n"
            "print(os.getpid(), flush=True)\n"
            "time.sleep(10)\n")
        command = [sys.executable, str(CLI), "dispatch", "--policy", str(self.policy),
                   "--agent", "codex", "--profile", "default", "--model", "example",
                   "--cwd", str(self.root), "--orca-bin", str(self.stub), "--"]
        with subprocess.Popen(command, env=self.env(),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            child_pid = None
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    self.assertTrue(selector.select(timeout=5), "Orca did not report its PID")
                    child_pid = int(process.stdout.readline())
                process.send_signal(signal.SIGINT)
                self.assertEqual(process.wait(timeout=1), -signal.SIGINT)
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)
            finally:
                if child_pid is not None:
                    try:
                        os.kill(child_pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                if process.poll() is None:
                    process.kill()

    @unittest.skipIf(os.name == "nt", "requires POSIX signals and pipe selectors")
    def test_wrapper_reaps_child_with_either_output_saturated(self):
        for saturated_fd in (1, 2):
            for break_other_stream in (False, True):
                with self.subTest(saturated_fd=saturated_fd, broken=break_other_stream):
                    self.check_saturated_output(saturated_fd, break_other_stream)

    def check_saturated_output(self, saturated_fd, break_other_stream):
        pidfile = self.root / "child.pid"
        pidfile.unlink(missing_ok=True)
        release = self.root / "break-output"
        release.unlink(missing_ok=True)
        self.stub = fake_orca(self.stub,
            "import os, threading, time\n"
            "from pathlib import Path\n"
            "def saturate():\n"
            "    while True:\n"
            f"        os.write({saturated_fd}, b'x' * 65536)\n"
            f"Path({str(pidfile)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
            "threading.Thread(target=saturate, daemon=True).start()\n"
            f"while not Path({str(release)!r}).exists():\n"
            "    time.sleep(0.01)\n"
            f"os.write({3 - saturated_fd}, b'hello')\n"
            "time.sleep(30)\n")
        command = [sys.executable, str(CLI), "dispatch", "--policy", str(self.policy),
                   "--agent", "codex", "--profile", "default", "--model", "example",
                   "--cwd", str(self.root), "--orca-bin", str(self.stub), "--"]
        with subprocess.Popen(command, env=self.env(),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            blocked, other = (process.stdout, process.stderr) if saturated_fd == 1 else (process.stderr, process.stdout)
            try:
                if break_other_stream:
                    other.close()
                with selectors.DefaultSelector() as selector:
                    selector.register(blocked, selectors.EVENT_READ)
                    self.assertTrue(selector.select(timeout=5), "Orca output did not arrive")
                # Leave the pipe unread so the relay stalls before triggering cleanup.
                time.sleep(0.2)
                if break_other_stream:
                    release.touch()
                else:
                    process.send_signal(signal.SIGINT)
                self.assertEqual(process.wait(timeout=2), 126 if break_other_stream else -signal.SIGINT)
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(pidfile.read_text(encoding="utf-8")), 0)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                if pidfile.exists():
                    try:
                        os.kill(int(pidfile.read_text(encoding="utf-8")), signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_closed_stdout_stops_dispatch_without_waiting_for_orca_exit(self):
        self.stub = fake_orca(self.stub,
            "import os, sys, time\n"
            "deadline = time.monotonic() + 10\n"
            "while time.monotonic() < deadline:\n"
            "    os.write(sys.stdout.fileno(), b'x' * 65536)\n")
        command = [sys.executable, str(CLI), "dispatch", "--policy", str(self.policy),
                   "--agent", "codex", "--profile", "default", "--model", "example",
                   "--cwd", str(self.root), "--orca-bin", str(self.stub), "--"]
        with subprocess.Popen(command, env=self.env(),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            process.stdout.close()
            try:
                self.assertNotEqual(process.wait(timeout=5), 0)
                self.assertTrue(process.stderr.read())
            finally:
                if process.poll() is None:
                    process.kill()

    def test_production_line_limit(self):
        lines = CLI.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(sum(bool(line.strip()) and not line.lstrip().startswith("#")
                                 for line in lines), 200)

    def test_draft_and_frozen_workspace(self):
        start = time.monotonic()
        self.assertEqual(self.dispatch().returncode, 0)
        self.assertLess(time.monotonic() - start, 3)
        self.assertFalse((self.root / ".local/state/conflux/v2").exists())
        self.calls.unlink()
        self.assert_rejected(self.dispatch(native=["--run=r"]))
        card = dict(goal="g", inputs="i", output="o", evidence="e", risk="low",
                    permission="read", deps=[], role="make", domain="code", difficulty="M")
        request = dict(project="p", task="t", run="r", owner="one", confirmed=True,
                       contract="secret", nodes={"a": card}, next="review", title="demo",
                       budget={"x": 1}, decisions=["no publish"])
        subprocess.run([sys.executable, str(CLI), "v2", "freeze"], cwd=self.root,
                       env=self.env(), input=json.dumps(request),
                       text=True, capture_output=True, check=True)
        path = self.root / ".local/state/conflux/v2/runs.json"
        before = path.read_bytes()
        self.assert_rejected(self.dispatch())
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.dispatch(cwd=self.root.parent).returncode, 0)

    def write_runs(self, runs):
        from conflux_state import digest
        path = self.root / ".local/state/conflux/v2/runs.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(data=runs, sha=digest(runs))), encoding="utf-8")

    def test_dispatch_skips_legacy_runs_without_workspace(self):
        self.write_runs({"old": {"nodes": {}}, "invalid": None, "partial": {"workspace": {}},
                         "other": {"workspace": str(self.root.parent)}})
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_called("codex")

    def test_dispatch_blocks_only_unfinished_current_runs(self):
        path = str(self.root.resolve())
        nodes = dict(a=dict(acceptance="passed"), b=dict(acceptance="pending"))
        for workspace in (path, dict(path=path)):
            self.write_runs(dict(old={}, current=dict(workspace=workspace, nodes=nodes)))
            result = self.dispatch()
            self.assert_rejected(result)
            self.assertIn("active frozen task", result.stderr)
        for flags in (dict(sealed=True), dict(status="archived"), dict(status="closed")):
            self.write_runs(dict(current=dict(workspace=path, nodes=nodes, **flags)))
            result = self.dispatch()
            self.assertEqual(result.returncode, 0, result.stderr)
        nodes["b"]["acceptance"] = "waived"
        self.write_runs(dict(current=dict(workspace=path, nodes=nodes, blocker="stale")))
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_local_rules_and_billing_alias(self):
        path = self.root / ".config/conflux/preferences.json"
        path.parent.mkdir(parents=True)
        for tier in ("disabled", "restricted", "avoid"):
            path.write_text(json.dumps(dict(version=1, rules=[dict(agent="codex", model="example", tier=tier)])))
            self.assert_rejected(self.dispatch())
            self.assert_rejected(self.dispatch(options=["--allow-avoid"]))
        self.routes[2]["billing"] = "payg"
        self.write_policy()
        self.assert_rejected(self.dispatch("claude", options=["--authorize-paid", "review"]))
