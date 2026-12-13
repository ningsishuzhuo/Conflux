import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from test_env import isolated_env
from test_handoff import NOTE
from test_token_gate import NOW, add_zero_agy_sample

ROOT = Path(__file__).resolve().parents[1]


class P1Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.env = isolated_env(self.home)
        self.key = dict(project="p", task="t", run="r")

    def cli(self, *args, data=None, code=0):
        proc = subprocess.run([sys.executable, ROOT / "conflux.py", *args], cwd=self.home,
                              input=json.dumps(data), text=True, capture_output=True, env=self.env)
        self.assertEqual(proc.returncode, code, proc.stderr)
        return json.loads(proc.stdout) if not code else None

    def test_protocol_input_review(self):
        card = dict(goal="g", inputs="v1", output="o", evidence="e", risk="low",
                    permission="read", deps=[], role="make", domain="code", difficulty="M")
        request = dict(self.key, owner="one", confirmed=True, contract="secret", nodes={"a": card},
                       next="review", title="demo", budget={"x": 8}, decisions=[])
        self.cli("v2", "freeze", data=dict(request, protocol="2.2"), code=2)
        file = self.home / "request file.json"
        file.write_text(json.dumps(request))
        self.cli("v2", "freeze", "--input", file)
        file.write_text(json.dumps(self.key))
        self.assertEqual(self.cli("v2", "status", "-f", file)["version"], 1)
        path = self.home / ".local/state/conflux/v2/runs.json"
        def state():
            return next(iter(json.loads(path.read_bytes())["data"].values()))
        self.assertEqual(state()["protocol"], "2.3")
        base = dict(self.key, owner="one", epoch=1, node="a", attempt="1")
        self.cli("v2", "intent", data=dict(base, version=1, action="make", target="site", pool="x",
                 reserve=5, balance=8, closing=1, expires=4000000000, authorized=True))
        self.cli("v2", "receipt", data=dict(base, version=2, dispatch="d", message="m",
                 result="done", evidence="checked", stopped=True, actual=2))
        accept = dict(base, version=3, state="passed", screen=True, independent=True, evidence="check",
                      review="APPROVE", reviewDispatch="other", artifactFingerprint="a"*64)
        for bad in [dict(reviewDispatch="d"), dict(reviewDispatch=" "), dict(artifactFingerprint="bad")]:
            self.cli("v2", "accept", data=accept | bad, code=2)
        self.cli("v2", "accept", data=accept)
        review = state()["nodes"]["a"]["reviews"][-1]
        self.assertEqual((review["reviewDispatch"], review["artifactFingerprint"]), ("other", "a"*64))

    def test_preflights_and_rows(self):
        for name in ("brain", "logs", "sessions"):
            (self.home / name).mkdir()
        add_zero_agy_sample(self.home / "brain")
        row = dict(timestamp=NOW, type="token_count", info=dict(total_token_usage=dict(input_tokens=7, output_tokens=2)))
        (self.home / "sessions/a.jsonl").write_text('{bad\n{}\n' + json.dumps(row))
        (self.home / "sessions/b.jsonl").write_text('{bad')
        self.env.update(CONFLUX_POLICY=str(ROOT / "policy.json"), PATH=str(self.home),
                        CONFLUX_FRICTION_FILE=str(self.home / "sessions/a.jsonl/friction.md"))
        usage = self.cli("usage", "--preflight", "--ledger", "ledger", "--now", NOW,
                         "--agy-brain-dir", "brain", "--agy-log-dir", "logs", "--codex-sessions-dir", "sessions")
        self.assertEqual(usage["codex_non_cache_tokens"], 9)
        for result in (usage, self.cli("v2", "preflight", data={})):
            self.assertTrue(result["orca_permissions"]["inherits_parent"])
            self.assertTrue(result["state_writability"]["ledger"]["writable"])
            self.assertFalse(result["state_writability"]["friction"]["writable"])
            self.assertTrue(result["state_writability"]["friction"]["hint"])

    def test_mixed_semantic_damage(self):
        from contextlib import redirect_stderr
        from io import StringIO
        from conflux_token_gate import session_tokens
        from conflux_usage import utc, window
        path = self.home / "mixed.jsonl"
        event = dict(timestamp=NOW, type="token_count")
        usage = dict(input_tokens=7, output_tokens=2)
        rows = [dict(event, info=dict(total_token_usage=usage)), dict(event, info="bad"),
                dict(event, info=dict(last_token_usage=[])), dict(event, payload=[]),
                dict(event, info=dict(total_token_usage=dict(usage, input_tokens=10)))]
        path.write_text("\n".join(map(json.dumps, rows)))
        with redirect_stderr(StringIO()) as warnings:
            self.assertEqual(session_tokens(path, utc(NOW), utc), 12)
        self.assertIn("skipped 3 damaged rows", warnings.getvalue())
        row = dict(ts=NOW, agent="codex", dispatch_id="one")
        rows = [row, [], dict(row, ts=None), dict(row, agent=[]), dict(row, dispatch_id={}),
                dict(row, dispatch_id="two")]
        path.write_text("\n".join(map(json.dumps, rows)))
        with redirect_stderr(StringIO()) as warnings:
            self.assertEqual(window(path, utc(NOW))["codex_calls"], 2)
        self.assertEqual(warnings.getvalue().count("skipping damaged ledger line"), 4)

    def test_cache(self):
        repo = self.home / "repo"
        (repo / "tests").mkdir(parents=True)
        (repo / "tests/test_sample.py").write_text("import unittest\nclass Example(unittest.TestCase):\n    def test_one(self): pass\n")
        def check(kind, code=0):
            proc = subprocess.run([sys.executable, ROOT / "conflux_check.py", kind], cwd=repo,
                                  env=dict(self.env, CONFLUX_CHECK_DEPS="fixture"), capture_output=True)
            self.assertEqual(proc.returncode, code, proc.stderr)
            return json.loads(proc.stdout)
        first = check("tests")
        self.env["SESSION_NOISE"] = "changed"
        self.assertEqual(check("tests"), dict(first, reused=True))
        with (repo / "large").open("wb") as large:
            large.truncate(16000001)
        self.assertIn("large", check("tests")["cacheReason"])
        self.assertFalse(check("invalid", 1)["ok"])

    def test_no_link(self):
        script = """import errno, pathlib, sys
from conflux_handoff import publish
def disallow(event, args):
    if event == 'os.link':
        raise OSError(errno.EXDEV, 'cross-device')
sys.addaudithook(disallow)
path = pathlib.Path(sys.argv[1])
data = sys.stdin.buffer.read()
print(publish(path, data), publish(path, data), publish(path, b'other'))
"""
        path = self.home / "note"
        result = subprocess.run([sys.executable, "-c", script, path], cwd=ROOT, env=self.env,
                                input=NOTE, capture_output=True, check=True)
        self.assertEqual(result.stdout.strip(), b"0 10 11")
        self.assertEqual(path.read_bytes(), NOTE)

    @unittest.skipIf(os.name == "nt", "POSIX installer")
    def test_policy_retry(self):
        for name in ("install.sh", "conflux_policy.py"):
            shutil.copy(ROOT / name, self.home)
        source = self.home / "policy.json"
        source.write_text("{}")
        target = self.home / ".config/conflux/policy.json"
        def install():
            return subprocess.run(["sh", "install.sh", "--skip-orca-check"], cwd=self.home,
                                  env=self.env, capture_output=True)
        self.assertNotEqual(install().returncode, 0)
        self.assertFalse(target.exists())
        shutil.copy(ROOT / "policy.json", source)
        self.assertEqual(install().returncode, 0)
        self.assertTrue(json.loads(target.read_bytes())["routes"])
