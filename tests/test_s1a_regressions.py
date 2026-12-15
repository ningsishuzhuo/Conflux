import json, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class S1aTests(unittest.TestCase):
    # A3 slow-launch / lock-free tests: launching a real dispatch takes a few seconds.
    def setUp(self):
        os.environ.pop("ORCA_AGENT_SESSION_ID", None)
        os.environ.pop("CONFLUX_COORD_HANDLE", None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.key = dict(project="p", task="t", run="r")
        self.write = dict(owner="one", epoch=1, version=1)
        self.card = dict(goal="g", inputs="v1", output="o", evidence="e", risk="low",
                         permission="read", deps=[], role="make", domain="code", difficulty="M")
        self.freeze = dict(owner="one", confirmed=True, contract="secret", nodes={"a": self.card},
                           next="review", title="demo", budget=dict(x=5, y=5), decisions=["no publish"])
        self.runs_path = self.home / ".local/state/conflux/v2/runs.json"

    def env(self, extra=None):
        e = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                 PATH=str(self.home) + os.pathsep + os.environ["PATH"],
                 CONFLUX_POLICY=str((ROOT / "policy.json").resolve()),
                 CONFLUX_LEDGER=str(self.home / "ledger.jsonl"))
        e.pop("CONFLUX_ROUTING", None)
        e.pop("CONFLUX_PREFERENCES", None)
        if extra:
            e.update(extra)
        return e

    def cli(self, op, bad=False, cwd=None, env_extra=None, expect_code=None, **kw):
        payload = self.key | kw
        if op == "freeze" and not bad:
            from test_v2 import seed_legacy
            seed_legacy(self, **kw)
            op, payload = "status", self.key | {"run": kw.get("run", self.key["run"])}
        p = subprocess.run([sys.executable, str(ROOT / "conflux.py"), "v2", op],
                           input=json.dumps(payload), text=True, capture_output=True, encoding="utf-8",
                           cwd=str(cwd or ROOT), env=self.env(env_extra))
        self.assertEqual(p.returncode, 2 if bad else 0, p.stderr)
        if expect_code:
            self.assertIn(f"reason={expect_code}", p.stderr)
            self.assertNotIn(str(self.home), p.stderr)
        return p.stdout if (op in ("progress", "handoff") or bad) else json.loads(p.stdout)

    def raw(self, op, payload, env_extra=None):
        return subprocess.run([sys.executable, str(ROOT / "conflux.py"), "v2", op],
                              input=payload if isinstance(payload, str) else json.dumps(payload),
                              text=True, capture_output=True, encoding="utf-8", cwd=str(ROOT), env=self.env(env_extra))

    def status(self, **kw):
        return self.cli("status", run=self.key["run"], **kw)

    def runs(self):
        return json.loads(self.runs_path.read_bytes())["data"]

    def only_run(self):
        self.assertEqual(len(self.runs()), 1)
        return next(iter(self.runs().values()))

    def sync_version(self, result=None):
        if result is not None and isinstance(result, dict) and "version" in result:
            self.write["version"] = result["version"]

    # --- A1 close / archive -------------------------------------------------
    def test_a1_close_blocks_inflight_allows_force_and_unfreezes(self):
        self.cli("freeze", **self.freeze)
        self.cli("intent", **self.write, node="a", action="publish", attempt="one", target="site",
                 pool="x", reserve=1, balance=8, closing=1, expires=4000000000, authorized=True)
        self.write["version"] = 2
        self.cli("close", True, expect_code="inflight_attempt", **self.write)
        # stale version must not close even with force
        self.cli("close", True, expect_code="stale_owner_or_version",
                 **(self.write | dict(version=1, force=True)))
        res = self.cli("close", **self.write, force=True)
        self.assertEqual(res["version"], 3)
        run = self.only_run()
        self.assertEqual(run["status"], "closed")
        self.assertIs(run["closed"], True)
        self.assertEqual(run["version"], 3)
        # closed runs are no longer an active freeze for unfrozen dispatch
        from conflux_adapter import check_unfrozen
        check_unfrozen(ROOT, root=self.runs_path.parent)
        # further mutations rejected
        self.write["version"] = 3
        self.cli("checkpoint", True, expect_code="already_closed", **self.write, next="x")

    def test_a1_archive_and_workspace_binding(self):
        self.cli("freeze", **self.freeze)
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        self.cli("archive", True, cwd=elsewhere, expect_code="workspace_mismatch", **self.write)
        res = self.cli("archive", **self.write)
        self.assertEqual(res["version"], 2)
        run = self.only_run()
        self.assertEqual(run["status"], "archived")
        self.assertIs(run["archived"], True)
        from conflux_adapter import check_unfrozen
        check_unfrozen(ROOT, root=self.runs_path.parent)

    # --- A2 fingerprint deadlock -------------------------------------------
    def test_a2_checkpoint_updates_or_untracks_changed_artifacts(self):
        self.cli("freeze", **self.freeze)
        f1, f2 = self.home / "a1.txt", self.home / "a2.txt"
        f1.write_text("v1"); f2.write_text("keep")
        self.sync_version(self.cli("checkpoint", **self.write, next="n1", files=[str(f1), str(f2)]))
        f1.write_text("v2")
        # checkpoint naming the changed file in files succeeds and re-fingerprints it
        self.sync_version(self.cli("checkpoint", **self.write, next="n2", files=[str(f1)]))
        # untrack a since-deleted file instead of failing forever
        f1.unlink(); f2.write_text("changed-other")
        self.sync_version(self.cli("checkpoint", **self.write, next="n3",
                                   untrackFiles=[str(f1)], files=[str(f2)]))
        run = self.only_run()
        self.assertNotIn(str(f1), run["artifacts"])
        self.assertIn(str(f2), run["artifacts"])
        # an untouched changed artifact still blocks ordinary mutations
        f2.write_text("changed-again")
        self.cli("checkpoint", True, expect_code="artifact_fingerprint_mismatch",
                 **self.write, next="n4")

    def test_a2_close_not_locked_by_changed_artifact(self):
        self.cli("freeze", **self.freeze)
        f = self.home / "art.txt"
        f.write_text("v1")
        self.sync_version(self.cli("checkpoint", **self.write, next="n1", files=[str(f)]))
        f.write_text("v2")
        self.sync_version(self.cli("close", **self.write))
        self.assertEqual(self.only_run()["status"], "closed")

    # --- A3 corrupt isolation + lock-free launch ---------------------------
    def test_a3_corrupt_runs_isolated_with_reason(self):
        self.cli("freeze", **self.freeze)
        self.runs_path.write_text("{}")
        self.cli("status", True, expect_code="runs_corrupted", run="r")

    def _routing(self, slow=False):
        from test_dispatch import fake_orca
        self.calls = self.home / "calls"
        self.spec = self.home / "spec"
        self.spec.write_text("read only")
        now = int(time.time())
        cat_path = self.home / ".local/state/conflux/v2/catalog_cache.json"
        cat_path.parent.mkdir(parents=True, exist_ok=True)
        cat_path.write_text(json.dumps({
            f"local:{ag}": dict(agent=ag, environment="local", status="ok", cachedAt=now,
                                models=[dict(id="example", resolvedModel="example", efforts=[], effortsKnown=True)])
            for ag in ("codex", "dsh", "claude", "antigravity")}), encoding="utf-8")
        sleep = "import time; time.sleep(3)\n" if slow else ""
        fake_orca(self.home / "orca", """import sys,json,pathlib
""" + sleep + """p=pathlib.Path(__file__).parent/'calls'
with p.open('a') as f: print(json.dumps(sys.argv[1:]),file=f)
if (p.parent/'fail').exists(): sys.exit(1)
print(json.dumps(dict(result=dict(dispatchId='live'+str(len(p.read_text().splitlines()))))))
""")
        c = dict(route=["codex", "default", "example"], pool="x", channel="one", available=True,
                 allowed=True, local=True, tools=[], ability=["make", "code", "M"], permissions=["read"],
                 risks=["low"], cost=2, seconds=5, quality=1)
        pool = dict(balance=10, closing=1, expires=4000000000)
        return dict(node="a", action="make", target="out", spec=str(self.spec), authorized=True,
                    candidates=[c], pools=dict(x=pool.copy(), y=pool.copy()))

    def test_a3_launch_runs_without_holding_runs_lock_and_persists_launching(self):
        q = self._routing(slow=True)
        self.cli("freeze", **self.freeze)
        proc = subprocess.Popen([sys.executable, str(ROOT / "conflux.py"), "v2", "dispatch"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", cwd=str(ROOT), env=self.env())
        try:
            proc.stdin.write(json.dumps(self.key | self.write | q))
            proc.stdin.close()
            deadline = time.time() + 8
            seen = ""
            while time.time() < deadline and proc.poll() is None:
                if self.runs_path.exists():
                    data = json.loads(self.runs_path.read_bytes())["data"]
                    attempts = [a for r in data.values() for n in r["nodes"].values() for a in n["attempts"]]
                    seen = attempts[0]["result"] if attempts else ""
                    if seen == "launching":
                        break
                time.sleep(0.05)
            self.assertEqual(seen, "launching")
            # a status read must not block behind the 3s launch / global lock
            t0 = time.time()
            st = self.status()
            self.assertLess(time.time() - t0, 2.5)
            self.assertEqual(st["nodes"]["a"]["attempts"][0]["result"], "launching")
            self.assertIn("启动中", self.cli("progress"))
            out = proc.stdout.read()
            err = proc.stderr.read()
            proc.stdout.close(); proc.stderr.close()
            proc.wait(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(proc.returncode, 0, err)
        result = json.loads(out)
        self.assertEqual(result["dispatch"], "live1")
        final = self.only_run()
        self.assertEqual(final["nodes"]["a"]["attempts"][0]["result"], "unknown")
        self.assertEqual(final["nodes"]["a"]["attempts"][0]["dispatch"], "live1")

    def test_launch_unmetered_pool_without_expires_succeeds(self):
        # Regression: unmetered pool may omit expires/balance/closing; select
        # used to clobber q["expires"] with None and launch() crashed on
        # None > now (TypeError), swallowed as black-box launch_failed.
        q = self._routing()
        q["pools"] = dict(x=dict(unmetered=True), y=dict(unmetered=True))
        self.cli("freeze", **self.freeze)
        # x/y are trusted only via explicit local policy pool config (H4
        # fail-closed): a payload self-claim alone must not be trusted.
        policy = json.loads((ROOT / "policy.json").read_text(encoding="utf-8"))
        policy["pools"] = dict(x=dict(unmetered=True), y=dict(unmetered=True))
        policy_path = self.home / "policy_unmetered.json"
        policy_path.write_text(json.dumps(policy), encoding="utf-8")
        res = self.cli("dispatch", env_extra=dict(CONFLUX_POLICY=str(policy_path)), **self.write, **q)
        self.assertEqual(res["dispatch"], "live1")
        calls = json.loads((self.home / "calls").read_text().splitlines()[0])
        self.assertEqual(calls[:2], ["orchestration", "worker-start"])
        self.assertIn("path:" + str(ROOT), calls)

    def test_failed_launch_reports_sanitized_orca_exit(self):
        q = self._routing()
        self.cli("freeze", **self.freeze)
        (self.home / "fail").touch()
        p = self.raw("dispatch", self.key | self.write | q)
        self.assertEqual(p.returncode, 2)
        self.assertIn("reason=launch_failed:orca_exit_1", p.stderr)
        self.assertNotIn(str(self.home), p.stderr)
        att = self.only_run()["nodes"]["a"]["attempts"][0]
        self.assertEqual(att["launchError"], "launch_failed:orca_exit_1")

    def test_a3_failed_launch_keeps_attempt_marks_failure(self):
        q = self._routing()
        self.cli("freeze", **self.freeze)
        (self.home / "fail").touch()
        p = self.raw("dispatch", self.key | self.write | q)
        self.assertEqual(p.returncode, 2)
        self.assertIn("reason=launch_failed", p.stderr)
        self.assertNotIn(str(self.home), p.stderr)
        run = self.only_run()
        att = run["nodes"]["a"]["attempts"][0]
        self.assertEqual(att["result"], "unknown")
        self.assertIs(att["launchFailed"], True)
        self.assertNotIn("dispatch", att)
        # duplicate dispatch still blocked while unknown is unreconciled
        self.write["version"] = run["version"]
        self.cli("dispatch", True, **self.write, **q)

    # --- A4 structured reason codes -----------------------------------------
    def test_a4_reason_codes_and_sanitization(self):
        self.cli("freeze", **self.freeze)
        p = self.raw("status", "{not json")
        self.assertEqual(p.returncode, 2)
        self.assertIn("reason=invalid_json", p.stderr)
        self.assertNotIn(str(self.home), p.stderr)
        self.assertIn("error: reason=invalid_json", p.stderr)
        p = self.raw("frobnicate", self.key)
        self.assertEqual(p.returncode, 2)
        self.assertIn("reason=unknown_op", p.stderr)
        # stale version
        self.cli("checkpoint", True, expect_code="stale_owner_or_version",
                 **(self.write | dict(version=99)), next="x")
        # missing confirmed on freeze
        bad = dict(self.freeze)
        bad.pop("node", None)
        p = self.raw("freeze", {**self.key, **bad, "confirmed": False})
        self.assertEqual(p.returncode, 2)
        self.assertIn("reason=missing_field:confirmed", p.stderr)

    # --- A5 user directive passthrough --------------------------------------
    def _unfrozen_env(self):
        policy = self.home / "policy.json"
        policy.write_text(json.dumps({"routes": [
            dict(agent="codex", profile="default", model="example", billing="subscription", keep_open_default=False),
            dict(agent="claude", profile="default", model="example", billing="paid", keep_open_default=False),
            dict(agent="antigravity", profile="default", model="example", billing="subscription", keep_open_default=False),
        ]}))
        from test_dispatch import fake_orca
        self.orca_bin = fake_orca(self.home / "orca", "import sys,json\nprint(json.dumps({'dispatchId':'d1'}))\n")
        prefs = self.home / ".config/conflux/preferences.json"
        prefs.parent.mkdir(parents=True, exist_ok=True)
        cache = self.home / ".local/state/conflux/v2/catalog_cache.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        cache.write_text(json.dumps({
            f"local:{agent}": dict(agent=agent, environment="local", status="ok", cachedAt=now,
                                   models=[dict(id="example", resolvedModel="example",
                                                efforts=[], effortsKnown=True)])
            for agent in ("codex", "antigravity", "claude", "dsh")
        }), encoding="utf-8")
        return policy, prefs

    def _unfrozen_dispatch(self, policy, agent="codex", options=(), cwd=None):
        return subprocess.run([sys.executable, str(ROOT / "conflux.py"), "dispatch", "--policy", str(policy),
                               "--agent", agent, "--profile", "default", "--model", "example",
                               "--cwd", str(cwd or self.home), "--orca-bin", str(self.orca_bin),
                               "--ledger", str(self.home / "ledger.jsonl"), *options, "--", "--json"],
                              capture_output=True, text=True, encoding="utf-8", cwd=str(ROOT), env=self.env())

    def test_a5_unfrozen_directive_bypasses_avoid_restricted_frozen_and_corrupt_but_not_disabled(self):
        policy, prefs = self._unfrozen_env()
        # active frozen run in this workspace
        self.cli("freeze", **self.freeze)
        run = self.only_run()
        ws = run.get("workspace") or {}
        # seed_legacy uses cwd workspace (= ROOT during freeze); unfrozen cwd=self.home differs.
        # Write a runs.json whose active run targets self.home explicitly instead:
        from conflux_state import digest, save
        root = self.runs_path.parent
        fake = dict(run)
        fake["workspace"] = dict(path=str(self.home.resolve()),
                                 device=self.home.stat().st_dev, inode=self.home.stat().st_ino)
        fake["nodes"] = {"a": dict(acceptance="pending")}
        data = {digest(fake["scope"] + [fake["run"]]): fake}
        save(root, self.runs_path, data)
        for tier in ("avoid", "restricted"):
            prefs.write_text(json.dumps(dict(version=1, rules=[dict(agent="codex", model="example", tier=tier)])))
            self.assertEqual(self._unfrozen_dispatch(policy).returncode, 2)
            self.assertEqual(self._unfrozen_dispatch(policy, options=("--user-directive", "explicit now")).returncode, 0)
        prefs.write_text(json.dumps(dict(version=1, rules=[dict(agent="codex", model="example", tier="disabled")])))
        self.assertEqual(self._unfrozen_dispatch(policy, options=("--user-directive", "explicit now")).returncode, 2)
        # corrupted runs.json: directive passes, plain dispatch fails closed with runs_corrupted
        prefs.write_text(json.dumps(dict(version=1, rules=[])))
        self.runs_path.write_text("{}")
        plain = self._unfrozen_dispatch(policy)
        self.assertEqual(plain.returncode, 2)
        self.assertIn("runs_corrupted", plain.stderr)
        self.assertEqual(self._unfrozen_dispatch(policy, options=("--user-directive", "explicit now")).returncode, 0)
        # paid + authorize-paid also counts as explicit directive
        self.assertEqual(self._unfrozen_dispatch(policy, agent="claude", options=("--authorize-paid", "review")).returncode, 0)

    def test_a5_frozen_directive_releases_dsh_and_avoid_but_keeps_disabled(self):
        from test_dispatch import fake_orca
        now = int(time.time())
        self.spec = self.home / "spec"
        self.spec.write_text("task")
        cat_path = self.home / ".local/state/conflux/v2/catalog_cache.json"
        cat_path.parent.mkdir(parents=True, exist_ok=True)
        fake_orca(self.home / "orca", """import sys,json,pathlib
root=pathlib.Path(__file__).parent
if sys.argv[1:3]==['agent','models']:
    print(json.dumps({'ok':True,'result':{'agent':sys.argv[sys.argv.index('--agent')+1],'models':[{'id':'example','resolvedModel':'example','efforts':[],'effortsKnown':True}]}})); sys.exit(0)
with (root/'calls').open('a') as f: print(json.dumps(sys.argv[1:]),file=f)
print(json.dumps(dict(result=dict(dispatchId='live'+str(len((root/'calls').read_text().splitlines()))))))
""")
        self.cli("catalog", agents=["dsh"])
        # high-risk write review-ish node that dsh normally cannot take
        self.card.update(role="review", risk="high", permission="read", tools=["audit"])
        self.cli("freeze", **self.freeze)
        cand = dict(route=["dsh", "default", "example"], pool="x", channel="one", available=True,
                    allowed=True, local=True, tools=["audit"], ability=["review", "code", "M"],
                    permissions=["read"], risks=["high"], cost=2, seconds=5, quality=1, independent=True)
        pool = dict(balance=10, closing=1, expires=4000000000)
        q = dict(node="a", action="review", target="out", spec=str(self.spec), authorized=True,
                 candidates=[cand], pools=dict(x=pool.copy()))
        # without directive: blocked
        self.cli("dispatch", True, **self.write, **q)
        # with request directive: allowed
        res = self.cli("dispatch", **self.write, **q, userDirective="user explicitly asked dsh review")
        self.assertEqual(res["agent"], "dsh")
        # disabled preference still blocks even with directive (fresh run, fresh target)
        self.key["run"] = "r2"
        self.write = dict(owner="one", epoch=1, version=1)
        q["target"] = "out-r2"
        self.cli("freeze", run="r2", **self.freeze)
        prefs = self.home / "prefs.json"
        prefs.write_text(json.dumps(dict(version=1, rules=[dict(agent="dsh", model="example", tier="disabled")])))
        self.cli("dispatch", True, env_extra={"CONFLUX_PREFERENCES": str(prefs)},
                 **self.write, **q, userDirective="explicit")
        # avoid preference is released by directive on a third run
        self.key["run"] = "r3"
        self.write = dict(owner="one", epoch=1, version=1)
        q["target"] = "out-r3"
        self.cli("freeze", run="r3", **self.freeze)
        prefs.write_text(json.dumps(dict(version=1, rules=[dict(agent="dsh", model="example", tier="avoid")])))
        res3 = self.cli("dispatch", env_extra={"CONFLUX_PREFERENCES": str(prefs)},
                        **self.write, **q, userDirective="explicit")
        self.assertEqual(res3["agent"], "dsh")

    # --- B1 accept guards ----------------------------------------------------
    def _done_node(self, suffix=""):
        self.cli("freeze", **self.freeze)
        self.cli("intent", **self.write, node="a", action="publish" + suffix, attempt="one" + suffix,
                 target="site" + suffix, pool="x", reserve=1, balance=8, closing=1,
                 expires=4000000000, authorized=True)
        self.write["version"] = 2
        self.sync_version(self.cli("receipt", **self.write, node="a", attempt="one" + suffix,
                                   dispatch="impl-1" + suffix, message="m" + suffix, result="done",
                                   evidence="checked", stopped=True, actual=0))

    def test_b1_reviewer_matches_coordinator_and_implementer(self):
        self._done_node()
        base = dict(node="a", state="passed", screen=True, independent=True, review="APPROVE", evidence="ok")
        self.cli("accept", True, expect_code="reviewer_matches_coordinator", **self.write, **base,
                 reviewerOwner="one")
        self.cli("accept", True, expect_code="reviewer_matches_coordinator", **self.write, **base,
                 reviewSession="one")
        self.cli("accept", True, expect_code="reviewer_matches_implementer", **self.write, **base,
                 reviewDispatch="impl-1", reviewerOwner="reviewer-2")
        self.sync_version(self.cli("accept", **self.write, **base, reviewDispatch="other-dispatch",
                                   reviewerOwner="reviewer-2"))

    def test_b1_request_changes_requires_rework_or_waiver(self):
        self._done_node()
        base = dict(node="a", state="passed", screen=True, independent=True, review="APPROVE", evidence="ok")
        self.sync_version(self.cli("feedback", **self.write, node="a", draft=self.write["version"],
                                   reason="REQUEST_CHANGES fix it", impact="blocking", state="pending"))
        self.cli("accept", True, expect_code="rework_required_after_request_changes", **self.write, **base)
        # explicit waiver with reason passes
        self.sync_version(self.cli("accept", **self.write, **base, waived=True, waiveReason="user accepted risk"))
        # fresh run: rework (new done attempt) also passes
        self.key["run"] = "r-b1"
        self.write = dict(owner="one", epoch=1, version=1)
        self._done_node(suffix="b")
        self.sync_version(self.cli("feedback", **self.write, node="a", draft=self.write["version"],
                                   reason="REQUEST_CHANGES fix it", impact="blocking", state="pending",
                                   invalidate=True))
        self.cli("intent", **self.write, node="a", action="publish2", attempt="two", target="site2",
                 pool="x", reserve=1, balance=8, closing=1, expires=4000000000, authorized=True,
                 reworkConfirmed=True)
        self.write["version"] += 1
        self.sync_version(self.cli("receipt", **self.write, node="a", attempt="two", dispatch="impl-2",
                                   message="m2", result="done", evidence="checked2", stopped=True, actual=0))
        self.sync_version(self.cli("accept", **self.write, **base))


if __name__ == "__main__":
    unittest.main()
