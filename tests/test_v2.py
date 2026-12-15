import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path


def seed_legacy(self, **kw):
    from conflux_state import _base_state, digest, save
    root = self.home / ".local/state/conflux/v2"
    root.mkdir(parents=True, exist_ok=True)
    path = root / "runs.json"
    runs = json.loads(path.read_bytes())["data"] if path.exists() else {}
    state = _base_state(self.key | kw)
    state.update(protocol="2.2", version=1, updated=state["start"], hash=digest(state["contract"]))
    key = digest(state["scope"] + [state["run"]])
    self.assertNotIn(key, runs)
    runs[key] = state
    save(root, path, runs)
    (root / "lock").write_bytes(b"initialized")


class RunTest(unittest.TestCase):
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
                           next="review", title="demo", budget="none", decisions=["no publish"])

    def cli(self, op, bad=False, **kw):
        if op == "freeze" and not bad:
            seed_legacy(self, **kw)
            op, kw = "status", {"run": kw.get("run", self.key["run"])}
        p = subprocess.run([sys.executable, "conflux.py", "v2", op],
                           input=json.dumps(self.key | kw), text=True, capture_output=True, encoding="utf-8",
                           env=dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home), PATH=str(self.home)+os.pathsep+os.environ["PATH"], CONFLUX_POLICY=str(Path("policy.json").resolve()), CONFLUX_LEDGER=str(self.home/"ledger.jsonl")))
        self.assertEqual(p.returncode, 2 if bad else 0, p.stderr)
        return p.stdout if op in ("progress", "handoff") or bad else json.loads(p.stdout)

    def test_resume(self):
        self.cli("freeze", **self.freeze)
        files = list(self.home.rglob("*"))
        for _ in range(10):
            self.assertEqual(self.cli("status")["version"], 1)
        self.assertEqual(files, list(self.home.rglob("*")))
        self.assertNotIn("secret", self.cli("progress"))
        self.cli("claim", **self.write, stopped=True, reconciled=True, new="two")
        self.cli("claim", True, **self.write, stopped=True, reconciled=True, new="three")

    def test_attempts(self):
        self.cli("freeze", **self.freeze)
        a = dict(node="a", action="publish", attempt="one", target="site", pool="x",
                 reserve=5, balance=8, closing=1, expires=4000000000, authorized=True)
        self.cli("intent", **self.write, **a)
        self.write.update(version=2)
        self.cli("intent", True, **self.write, **(a | dict(attempt="two")))
        r = dict(node="a", attempt="one", message="m", dispatch="d", result="absent",
                 evidence="checked", stopped=True, actual=0)
        self.cli("receipt", **self.write, **r)
        self.write.update(version=3)
        self.cli("intent", **self.write, **(a | dict(attempt="two", takeover=True)))
        self.write.update(version=4)
        self.cli("receipt", True, **self.write, **(r | dict(message="late", result="done")))
        self.cli("feedback", True, **self.write, node="a", draft=1, reason="old")
        self.cli("feedback", **self.write, node="a", draft=4, reason="private", impact="a", state="pending")
        table = self.cli("progress")
        self.assertNotIn("private", table)
        self.assertIn("反馈 v4", table)
        self.assertIn("待处理", table)

    def routing(self):
        from test_dispatch import fake_orca
        self.calls = self.home/"calls"
        self.spec = self.home/"spec"
        self.spec.write_text("read only")
        cat_path = self.home / ".local/state/conflux/v2/catalog_cache.json"
        cat_path.parent.mkdir(parents=True, exist_ok=True)
        now = int(__import__("time").time())
        cat_path.write_text(json.dumps({
            f"local:{ag}": dict(agent=ag, environment="local", status="ok", cachedAt=now,
                                models=[dict(id="example", resolvedModel="example", efforts=[], effortsKnown=True)])
            for ag in ("codex", "dsh", "claude", "antigravity")
        }), encoding="utf-8")
        fake_orca(self.home/"orca", """import sys,json,pathlib
p=pathlib.Path(__file__).parent/'calls'
if sys.argv[1:3]==['terminal','show']:
    print(json.dumps(dict(ok=True,result=dict(terminal=dict(handle='terminal:1',
        worktreeId='wrong' if (p.parent/'wrong').exists() else 'child-parent')))))
    sys.exit()
if sys.argv[1:3]==['worktree','show']:
    assert sys.argv[4]=='path:'+str(pathlib.Path.cwd().resolve())
    print(json.dumps(dict(ok=True,result=dict(worktree=dict(id='child-parent',repoId='repo',
        path=str(pathlib.Path.cwd().resolve()),identity=dict(executionHostId='local'))))))
    sys.exit()
with p.open('a') as f: print(json.dumps(sys.argv[1:]),file=f)
if (p.parent/'fail').exists(): sys.exit(1)
if (p.parent/'empty').exists(): print('{}'); sys.exit(0)
print(json.dumps(dict(result=dict(dispatchId='live'+str(len(p.read_text().splitlines()))))))
""")
        self.freeze["budget"] = dict(x=5,y=5)
        c = dict(route=["codex","default","example"],pool="x",channel="one",available=True,
                 allowed=True,local=True,tools=[],ability=["make","code","M"],permissions=["read"],
                 risks=["low"],cost=2,seconds=5,quality=1)
        other = c | dict(route=["dsh","default","example"],pool="y",channel="two",poolQualified=True)
        pool = dict(balance=10,closing=1,expires=4000000000)
        return dict(node="a",action="make",target="out",spec=str(self.spec),authorized=True,
                    candidates=[c,other], pools=dict(x=pool.copy(),y=pool.copy()))

    def test_dispatch_once(self):
        q = self.routing()
        self.cli("freeze", **self.freeze)
        result = self.cli("dispatch", **self.write, **q)
        self.assertEqual(result["dispatch"], "live1")
        self.assertIn("codex", self.calls.read_text())
        self.cli("dispatch", True, **self.write, **q)
        self.write.update(version=result["version"])
        self.cli("dispatch", True, **self.write, **q)
        self.assertEqual(len(self.calls.read_text().splitlines()),1)
        self.assertIn("codex",self.cli("progress"))
        self.assertTrue(next(self.home.rglob("ledger.jsonl")).is_file())

    def test_unknown_and_fallback(self):
        q = self.routing()
        self.cli("freeze", **self.freeze)
        flag = self.home/"fail"
        flag.touch()
        self.cli("dispatch", True, **self.write, **q)
        snapshot = self.cli("status")
        self.write.update(version=snapshot["version"])
        self.cli("dispatch",True,**self.write,**q)
        self.assertEqual(len(self.calls.read_text().splitlines()),1)
        flag.unlink()
        first = snapshot["nodes"]["a"]["attempts"][0]
        result = self.cli("receipt",**self.write,node="a",attempt=first["attempt"],message="m",
                           dispatch="request",result="absent",evidence="checked",stopped=True,retry=q)
        self.assertEqual(result["agent"],"dsh")
        self.assertNotEqual(result["attempt"],first["attempt"])
        self.write.update(version=result["version"])
        self.cli("receipt",True,**self.write,node="a",attempt=result["attempt"],message="m2",
                 dispatch="live2",result="absent",evidence="checked",stopped=True,retry=q)
        self.assertEqual(len(self.calls.read_text().splitlines()),2)

    def test_filter_and_cost(self):
        q = self.routing()
        self.cli("freeze", **self.freeze)
        a,b = q["candidates"]
        for changes in (dict(permissions=[]),dict(allowed=False),dict(route=["codex","wrong","example"]),dict(risks=[]),
                        dict(route=["claude","default","example"]),dict(cost=6),
                        dict(route=["antigravity","default","example"])):
            self.cli("dispatch",True,**self.write,**(q | dict(candidates=[a | changes])))
        self.assertFalse(self.calls.exists())
        a.update(failure=.5,recovery=5)
        self.assertEqual(self.cli("dispatch",**self.write,**q)["agent"],"dsh")

    def test_corrupt_and_changed(self):
        self.cli("freeze", **self.freeze)
        f = self.home/"artifact"
        f.write_text("v1")
        self.cli("checkpoint", **self.write, next="next", files=[str(f)])
        f.write_text("v2")
        self.write.update(version=2)
        self.cli("claim", True, **self.write, stopped=True, reconciled=True, new="two")
        next(self.home.rglob("runs.json")).write_text("{}")
        self.cli("status", True)
        self.cli("freeze", True, **self.freeze)

    def test_pool_race(self):
        from concurrent.futures import ThreadPoolExecutor
        for run in ("r","s"):
            self.cli("freeze", run=run, **self.freeze)
        self.assertEqual(len(self.cli("status", **dict(run="r"))["nodes"]),1)
        def attempt(run):
            q = self.key | self.write | dict(run=run, node="a", action="make", attempt=run,
                target=run, pool="shared", reserve=5, balance=8, closing=1, expires=4000000000, authorized=True)
            return subprocess.run([sys.executable,"conflux.py","v2","intent"],input=json.dumps(q),
                text=True,capture_output=True,encoding="utf-8",env=dict(os.environ,HOME=str(self.home),USERPROFILE=str(self.home))).returncode
        with ThreadPoolExecutor(2) as workers:
            self.assertEqual(sorted(workers.map(attempt,["r","s"])), [0,2])
        del self.key["run"]
        self.assertEqual(len(self.cli("status")),2)

    def test_review_and_table(self):
        self.cli("freeze", **(self.freeze | dict(next="<script>")))
        self.cli("intent", **self.write, node="a", action="make", attempt="1", target="site", pool="x",
                 reserve=5, balance=8, closing=1, expires=4000000000, authorized=True)
        self.write.update(version=2)
        self.cli("receipt", **self.write, node="a", attempt="1", dispatch="d", message="m",
                 result="done", evidence="checked", stopped=True, executor="local-checker")
        self.write.update(version=3)
        q = dict(node="a", state="passed", screen=True, independent=True, evidence="check")
        self.cli("accept", True, **self.write, **q, review="REQUEST_CHANGES")
        self.cli("accept", **self.write, **q, review="APPROVE")
        self.assertEqual(len(self.cli("handoff",node="a").splitlines()),6)
        files = list(self.home.rglob("*"))
        table = self.cli("progress")
        self.assertNotIn("<script>",table)
        self.assertIn("已通过 1 / 1", table)
        self.assertIn("验收证据", table)
        self.assertIn("local-checker", table)
        self.assertIn("UTC", table)
        self.assertIn("开始时间", table)
        self.assertIn("结束时间", table)
        self.assertNotIn("checked", table)
        self.assertEqual(files,list(self.home.rglob("*")))
        self.assertIn("| 阶段 |",table)

    def test_replay(self):
        rows = [dict(input=str(i), isolated=True, blind=True, approved=True, violations=[],
                     old={"seconds":10,"quality.miss":0}, new={"seconds":8,"quality.miss":0}) for i in range(3)]
        for domain in ("code","research","report","copy","ppt","unknown"):
            q = dict(role="make",domain=domain,difficulty="M",channel="x",version="v1",effort="high",
                     tools="local",checker="c",minimum=3,smoke=[True]*3,pairs=rows,
                     tolerance={"seconds":0,"quality.miss":0})
            self.assertTrue(self.cli("replay",**q)["eligible"])
        rows[1]["violations"]=["duplicate"]
        self.assertFalse(self.cli("replay",**q)["eligible"])

    def test_dependency_invalidation_and_revalidation(self):
        child = self.card | dict(deps=["a"])
        nodes = dict(a=self.card, idle=child, absent=child, finished=child,
                     live=child, external=child | dict(role="operate"),
                     nested=child | dict(deps=["finished"]), unrelated=self.card)
        self.cli("freeze", **(self.freeze | dict(nodes=nodes)))

        def write(op, node, bad=False, **fields):
            result = self.cli(op, bad, **self.write, node=node, **fields)
            if not bad:
                self.write["version"] = result["version"]

        def start(node, number=1, bad=False, takeover=False):
            write("intent", node, bad, attempt=node+str(number), target=node,
                  action=node+str(1 if takeover else number), pool="x", reserve=1,
                  balance=20, closing=1, expires=4000000000, authorized=True,
                  takeover=takeover, reworkConfirmed=True)

        def receipt(node, number=1, result="done", bad=False):
            key = node+str(number)
            write("receipt", node, bad, attempt=key, message="m"+key, dispatch="d"+key,
                  result=result, stopped=True, actual=0, evidence="checked")

        def review(node, state="passed", bad=False):
            write("accept", node, bad, state=state, screen=True, independent=True,
                  review="APPROVE", evidence="reviewed", userConfirmed=True)

        for name in ("a", "finished", "nested", "external", "unrelated"):
            start(name)
            receipt(name)
            review(name)
        start("absent")
        receipt("absent", result="absent")
        start("live")
        review("a", "returned")
        snapshot = self.cli("status")["nodes"]
        for name, state in dict(idle="pending", absent="void", finished="void",
                                nested="void", live="void", external="void", unrelated="passed").items():
            with self.subTest(node=name):
                self.assertEqual(snapshot[name]["acceptance"], state)
        start("idle", bad=True)
        start("absent", 2, bad=True, takeover=True)
        start("a", 2)
        receipt("a", 2)
        review("a")
        start("live", 2, bad=True)
        receipt("live")
        for name in ("finished", "live", "external"):
            review(name, bad=True)
            review(name, "waived", bad=True)
        start("external", 2, bad=True)
        for name in ("idle", "absent", "finished", "nested", "live"):
            number = 1 if name == "idle" else 2
            start(name, number, takeover=name == "absent")
            current = self.cli("status")["nodes"][name]
            self.assertEqual(current["acceptance"], "pending")
            self.assertFalse(current["evidence"])
            if number == 2:
                receipt(name, 1, bad=True)
            receipt(name, number)
            review(name)
        review("a", "void")
        self.assertEqual(self.cli("status")["nodes"]["nested"]["acceptance"], "void")

    def test_review_and_pool_guards(self):
        q = self.routing()
        self.card.update(role="review",risk="high",tools=["audit"])
        self.cli("freeze",**self.freeze)
        a,b = q["candidates"]
        for c in (a,b):
            c.update(ability=["review","code","M"],risks=["high"],tools=["audit"])
        b.update(independent=True)
        self.cli("dispatch",True,**self.write,**q)
        a.update(independent=True)
        for state in (dict(frozen=True),dict(expires=0),dict(balance=2)):
            pools = q["pools"] | dict(x=q["pools"]["x"] | state)
            self.cli("dispatch",True,**self.write,**(q | dict(pools=pools)))
        self.assertFalse(self.calls.exists())
        self.assertEqual(self.cli("dispatch",**self.write,**q)["agent"],"codex")

    def test_paid_exact_grant_and_routing_config(self):
        q = self.routing()
        a,b = q.pop("candidates")
        a.update(route=["claude","default","example"])
        config = self.home/".config/conflux/routing.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps(dict(candidates=[a])))
        self.cli("freeze",**self.freeze)
        q["pools"]["x"]["currency"]="USD"
        grant = dict(route=a["route"],channel="one",purpose="review",owner="one",epoch=1,
                     run="r",version=1,node="a",authorized=True,cap=2,currency="USD")
        for change in (dict(cap=1),dict(version=True),dict(epoch=True),dict(authorized=False),dict(owner="stale"),dict(route=b["route"]),
                       dict(route=["codex","default","example"]), dict(expires=1), dict(version=0),
                       dict(channel="other"),dict(currency="CNY"),dict(purpose=" ")):
            self.cli("dispatch",True,**self.write,**q,paid=grant|change)
        self.assertFalse(self.calls.exists())
        self.assertEqual(self.cli("dispatch",**self.write,**q,paid=grant)["agent"],"claude")

    def test_missing_receipt_locks_and_progress_is_read_only(self):
        q = self.routing()
        self.cli("freeze", **self.freeze)
        (self.home/"empty").touch()
        self.cli("dispatch", True, **self.write, **q)
        state = self.cli("status")
        self.assertEqual(state["nodes"]["a"]["attempts"][0]["result"], "unknown")
        self.write["version"] = state["version"]
        self.cli("dispatch", True, **self.write, **q)
        files = {p:p.read_bytes() for p in self.home.rglob("*") if p.is_file()}
        self.assertIn("结果未知",self.cli("progress"))
        self.assertEqual(files,{p:p.read_bytes() for p in self.home.rglob("*") if p.is_file()})
        self.assertEqual(len(self.calls.read_text().splitlines()),1)

    def test_wrapper_documented_inputs(self):
        import re
        self.routing()
        root = Path(__file__).resolve().parents[1]
        section = (root/"docs/cli-contract.md").read_text(encoding="utf-8").split("### 自动派单示例")[1]
        freeze,key,request = [json.loads(v) for v in re.findall(r'```json\n(.*?)\n```',section,re.S)[:3]]
        request.update(spec=str(self.spec))
        request["pools"]["weekly"]["expires"] = 4000000000
        config = self.home/".config/conflux"
        config.mkdir(parents=True)
        (config/"policy.json").write_text((root/"policy.json").read_text(encoding="utf-8").replace('"example"','"default"'), encoding="utf-8")
        env = dict(os.environ, HOME=str(self.home),USERPROFILE=str(self.home),
                   PATH=str(self.home)+os.pathsep+os.environ["PATH"],
                   CONFLUX_POLICY=str(config/"policy.json"),
                   CONFLUX_LEDGER=str(self.home/"ledger.jsonl"))
        env.pop("CONFLUX_ROUTING",None)
        wrapper = root/"bin"/("conflux.cmd" if os.name=="nt" else "conflux")
        for op, payload in (("freeze",freeze),("dispatch",request),("progress",key)):
            p = subprocess.run([str(wrapper),"v2",op],input=json.dumps(payload),env=env,
                               capture_output=True,text=True,encoding="utf-8")
            self.assertEqual(p.returncode,0,p.stderr)
        self.assertIn("codex",p.stdout)
        self.assertNotIn("--model",json.loads(self.calls.read_text()))
        self.assertFalse((config/"routing.json").exists())

    def test_budget_counts_settled_cost(self):
        q = self.routing()
        q["candidates"] = q["candidates"][:1]
        self.freeze["nodes"]["b"] = self.card.copy()
        self.cli("freeze",**self.freeze)
        result = self.cli("dispatch",**self.write,**q)
        self.write.update(version=result["version"])
        state = self.cli("receipt",**self.write,node="a",attempt=result["attempt"],dispatch="live1",
                         message="m",result="done",stopped=True,evidence="checked",actual=4)
        self.write.update(version=state["version"])
        self.cli("dispatch",True,**self.write,**(q | dict(node="b",target="other")))
        self.assertEqual(len(self.calls.read_text().splitlines()),1)

    def test_without_catalog(self):
        q = self.routing()
        q.pop("candidates")
        self.card.update(domain="report",role="design")
        self.cli("freeze", **self.freeze)
        p = q["pools"]["x"]
        p.update(agent="codex",available=True,cost=2,seconds=60)
        for change in (dict(available=False),dict(local=False),dict(allowed=False),dict(reserve=9),dict(agent="claude"),dict(agent="other"),
                       dict(cost=0),dict(balance=1),dict(expires=0)):
            self.cli("dispatch",True,**self.write,**(q | dict(pools=dict(x=p|change))))
        config = self.home/".config/conflux/routing.json"
        config.parent.mkdir(parents=True)
        for content in ("{", '{"candidates":[]}', '{"candidates":null}'):
            config.write_text(content)
            self.cli("dispatch",True,**self.write,**q)
        config.unlink()
        from unittest.mock import patch
        with patch.dict(os.environ,CONFLUX_ROUTING=str(config)):
            self.cli("dispatch",True,**self.write,**q)
        self.assertFalse(self.calls.exists())
        result = self.cli("dispatch",**self.write,**q)
        self.assertEqual(result["agent"],"codex")
        self.assertFalse(config.exists())

    def test_no_catalog_does_not_infer_privileges(self):
        q = self.routing()
        q.pop("candidates")
        q["pools"]["x"].update(agent="codex",available=True,cost=2,seconds=60)
        self.freeze["nodes"] = {str(i):self.card | change for i,change in enumerate(
            (dict(role="review"),dict(role="operate"),dict(risk="high"),dict(permission="write"),
             dict(tools=["browser"]),dict(minimum=2)))}
        self.cli("freeze", **self.freeze)
        for name in self.freeze["nodes"]:
            self.cli("dispatch",True,**self.write,**(q | dict(node=name)))
        self.assertFalse(self.calls.exists())

    def test_frozen_directory_and_selector(self):
        q = self.routing()
        self.cli("freeze", **self.freeze)
        elsewhere = self.home/"other workspace"
        elsewhere.mkdir()
        p = subprocess.run([sys.executable,str(Path("conflux.py").resolve()),"v2","dispatch"],
                           input=json.dumps(self.key | self.write | q),text=True,capture_output=True,encoding="utf-8",
                           cwd=elsewhere,env=dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                           PATH=str(self.home)+os.pathsep+os.environ["PATH"],
                           CONFLUX_POLICY=str(Path("policy.json").resolve()),
                           CONFLUX_LEDGER=str(self.home/"ledger.jsonl")))
        self.assertEqual(p.returncode,2)
        self.assertFalse(self.calls.exists())
        self.assertEqual(self.cli("status")["version"],1)
        self.cli("dispatch",**self.write,**q)
        args = json.loads(self.calls.read_text())
        self.assertEqual(args[args.index("--worktree")+1],"path:"+str(Path.cwd().resolve()))
        self.assertNotIn(str(Path.cwd()),self.cli("progress"))

    def test_child_cannot_guess_parent(self):
        q = self.routing()
        self.card["worktree"] = "new-child"
        self.cli("freeze",**self.freeze)
        self.cli("dispatch",True,**self.write,**q)
        self.assertEqual(self.cli("status")["version"],1)
        self.assertFalse(self.calls.exists())
        wrong = self.home/"wrong"
        wrong.touch()
        q["from"] = "terminal:1"
        self.cli("dispatch",True,**self.write,**q)
        self.assertFalse(self.calls.exists())
        wrong.unlink()
        self.cli("dispatch",**self.write,**q)
        args = json.loads(self.calls.read_text())
        self.assertEqual(args[args.index("--worktree")+1],"new-child")
        self.assertEqual(args[args.index("--repo")+1],"id:repo")
        self.assertEqual(args[args.index("--from")+1],"terminal:1")
        self.assertNotIn("current",args)

    def test_retry_keeps_frozen_worktree(self):
        q = self.routing()
        self.cli("freeze",**self.freeze)
        self.cli("dispatch",True,**self.write,**q,worktree="current")
        first = self.cli("dispatch",**self.write,**q)
        self.write.update(version=first["version"])
        self.cli("receipt",**self.write,node="a",attempt=first["attempt"],message="m",
                 dispatch="live1",result="absent",evidence="checked",stopped=True,retry=q)
        commands = [json.loads(row) for row in self.calls.read_text().splitlines()]
        self.assertEqual(len(commands),2)
        for cmd in commands:
            self.assertEqual(cmd[cmd.index("--worktree")+1],"path:"+str(Path.cwd().resolve()))


class MainV2InputTests(unittest.TestCase):
    def _stdin(self, text="", tty=False):
        import io
        class FakeStdin(io.StringIO):
            def __init__(self):
                super().__init__(text)
                self.reads = 0
            def read(self, *args):
                self.reads += 1
                return super().read(*args)
            def isatty(self):
                return tty
        return FakeStdin()

    def _call(self, argv, stdin, env=None):
        import io
        from unittest.mock import patch
        from conflux_state import main_v2
        out, err = io.StringIO(), io.StringIO()
        patches = [patch.object(sys, "stdin", stdin), patch.object(sys, "stdout", out),
                   patch.object(sys, "stderr", err)]
        if env:
            patches.append(patch.dict(os.environ, env))
        for item in patches:
            item.start()
        try:
            return main_v2(argv), out.getvalue(), err.getvalue()
        except SystemExit as exc:
            exc._stdout, exc._stderr = out.getvalue(), err.getvalue()
            raise
        finally:
            for item in patches:
                item.stop()

    def test_unknown_op_and_schema_exit_before_stdin(self):
        from unittest.mock import patch
        import io
        from conflux_state import main_v2
        for argv in (["statusx"], ["schema", "bogus"]):
            stdin = self._stdin()
            with patch.object(sys, "stdin", stdin), patch.object(sys, "stdout", io.StringIO()), \
                 patch.object(sys, "stderr", io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    main_v2(argv)
            self.assertEqual(error.exception.code, 2)
            self.assertEqual(stdin.reads, 0)

    def test_tty_without_input_never_reads(self):
        stdin = self._stdin(tty=True)
        with self.assertRaises(SystemExit) as error:
            self._call(["status"], stdin)
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(stdin.reads, 0)

    def test_non_tty_stdin_timeout(self):
        import time
        read_fd, write_fd = os.pipe()
        stdin = self._stdin()
        stdin.fileno = lambda: read_fd
        try:
            start = time.time()
            with self.assertRaises(SystemExit) as error:
                self._call(["status"], stdin, {"CONFLUX_V2_STDIN_TIMEOUT": "0.2"})
            self.assertEqual(error.exception.code, 2)
            self.assertLess(time.time() - start, 3)
            self.assertIn("reason=missing_input", error.exception._stderr)
            self.assertEqual(stdin.reads, 0)
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_explicit_dash_reads_tty_stdin_without_timeout(self):
        payload = {"base": {"version": 1, "rules": []}, "override": {"version": 1, "rules": []}}
        stdin = self._stdin(json.dumps(payload), tty=True)
        code, out, err = self._call(["merge-prefs", "--input", "-"], stdin)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), payload["base"])

    def test_schema_listing_and_freeze(self):
        stdin = self._stdin()
        code, out, err = self._call(["schema"], stdin)
        self.assertEqual(code, 0)
        self.assertEqual(stdin.reads, 0)
        listing = json.loads(out)
        self.assertEqual(set(listing), {"ops"})
        for op in ("freeze", "dispatch", "receipt", "accept", "checkpoint", "status", "preflight", "close", "archive"):
            self.assertIn(op, listing["ops"])
        for target in ("freeze", "dispatch", "receipt", "accept", "checkpoint", "status", "preflight", "close", "archive"):
            stdin = self._stdin()
            code, out, err = self._call(["schema", target], stdin)
            self.assertEqual(code, 0, err)
            self.assertEqual(stdin.reads, 0)
            payload = json.loads(out)
            self.assertEqual(payload["op"], target)
            self.assertIn("required", payload)
            self.assertIn("optional", payload)
            self.assertIsInstance(payload["example"], dict)
        self.assertIn("budget", json.loads(self._call(["schema", "freeze"], self._stdin())[1])["required"])

    def test_missing_field_hint_line(self):
        payload = dict(project="p", task="t", run="r", owner="o", confirmed=True, contract="c",
                       nodes={"a": dict(goal="g", inputs="i", output="o", evidence="e", risk="low",
                                        permission="read", deps=[], role="make", domain="code", difficulty="M")},
                       decisions=[], next="n", budget={"p": 1})
        with self.assertRaises(SystemExit) as error:
            self._call(["freeze"], self._stdin(json.dumps(payload)))
        self.assertEqual(error.exception.code, 2)
        self.assertIn("reason=missing_field:title", error.exception._stderr)
        self.assertIn("action=fill_required_field", error.exception._stderr)

    def test_preflight_pool_template(self):
        card = dict(goal="g", inputs="i", output="o", evidence="e", risk="low", permission="read",
                    deps=[], role="make", domain="code", difficulty="M")
        freeze = dict(project="p", task="t", run="r", owner="o", confirmed=True, contract="c",
                      nodes={"a": card}, decisions=[], next="n", title="demo",
                      budget={"x": 5, "y": 5}, coordPool="x")
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                   PATH=str(self.home) + os.pathsep + os.environ["PATH"],
                   CONFLUX_POLICY=str(Path("policy.json").resolve()),
                   CONFLUX_LEDGER=str(self.home / "ledger.jsonl"))
        env.pop("CONFLUX_ROUTING", None)
        pops = subprocess.run([sys.executable, "conflux.py", "v2", "freeze"], input=json.dumps(freeze),
                              text=True, capture_output=True, encoding="utf-8", env=env)
        self.assertEqual(pops.returncode, 0, pops.stderr)
        runs_path = self.home / ".local/state/conflux/v2/runs.json"
        before = runs_path.read_bytes()
        hit = subprocess.run([sys.executable, "conflux.py", "v2", "preflight"],
                             input=json.dumps(dict(project="p", task="t", run="r")),
                             text=True, capture_output=True, encoding="utf-8", env=env)
        self.assertEqual(hit.returncode, 0, hit.stderr)
        self.assertEqual(runs_path.read_bytes(), before)
        result = json.loads(hit.stdout)
        self.assertEqual(result["coordPool"], "x")
        pools = result["dispatchPoolsTemplate"]["pools"]
        self.assertEqual(pools["x"], {"balance": None, "closing": 0, "expires": None, "unmetered": False})
        self.assertEqual(pools["y"], pools["x"])
        self.assertEqual(set(result["measurementRequired"]),
                         {"pools.x.balance", "pools.x.expires", "pools.y.balance", "pools.y.expires"})
        miss = subprocess.run([sys.executable, "conflux.py", "v2", "preflight"],
                              input=json.dumps(dict(project="p", task="t", run="absent")),
                              text=True, capture_output=True, encoding="utf-8", env=env)
        self.assertEqual(miss.returncode, 0, miss.stderr)
        missed = json.loads(miss.stdout)
        self.assertEqual(missed["dispatchPoolsTemplate"]["pools"], {})
        self.assertIsNone(missed["coordPool"])
        self.assertEqual(missed["measurementRequired"], [])
        bare = subprocess.run([sys.executable, "conflux.py", "v2", "preflight"], input="{}",
                              text=True, capture_output=True, encoding="utf-8", env=env)
        self.assertEqual(bare.returncode, 0, bare.stderr)
        self.assertEqual(json.loads(bare.stdout)["dispatchPoolsTemplate"]["pools"], {})

    def setUp(self):
        os.environ.pop("ORCA_AGENT_SESSION_ID", None)
        os.environ.pop("CONFLUX_COORD_HANDLE", None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()


class WindowsCiRegressionTests(unittest.TestCase):
    def test_exclusive_lock_yields_locked_handle_and_releases_on_error(self):
        import threading, time
        from conflux_handoff import exclusive_lock
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "lock"
            seen, held, release = {}, threading.Event(), threading.Event()
            def holder():
                try:
                    with exclusive_lock(lock) as guard:
                        seen["guard"] = guard is not None
                        seen["end"] = guard.seek(0, 2)
                        guard.write(b"initialized")
                        guard.flush()
                        held.set()
                        release.wait(10)
                except BaseException as error:  # surfaced in the main thread below
                    seen["error"] = error
                    held.set()
            worker = threading.Thread(target=holder, daemon=True)
            worker.start()
            self.assertTrue(held.wait(10))
            self.assertEqual(seen, {"guard": True, "end": 0})
            acquired = threading.Event()
            def contender():
                with exclusive_lock(lock):
                    acquired.set()
            waiting = threading.Thread(target=contender, daemon=True)
            waiting.start()
            time.sleep(0.3)
            self.assertFalse(acquired.is_set())
            release.set()
            worker.join(10)
            self.assertTrue(acquired.wait(10))
            waiting.join(10)
            with self.assertRaises(RuntimeError):
                with exclusive_lock(lock):
                    raise RuntimeError("boom")
            done, content = threading.Event(), {}
            def reacquire():
                try:
                    with exclusive_lock(lock) as guard:
                        guard.seek(0)
                        content["data"] = guard.read()
                except BaseException as error:
                    content["error"] = error
                finally:
                    done.set()
            threading.Thread(target=reacquire, daemon=True).start()
            self.assertTrue(done.wait(10))
            self.assertEqual(content, {"data": b"initialized"})

    def test_orca_cmd_resolution_uses_path_lookup(self):
        import shutil
        from unittest.mock import patch
        import conflux_catalog, conflux_routing
        from test_dispatch import fake_orca
        with tempfile.TemporaryDirectory() as directory:
            bindir = Path(directory)
            wrapper = fake_orca(bindir / "orca", "import sys\nprint('{}')\n")
            calls = []
            def fake_run(cmd, **kw):
                calls.append(cmd)
                payload = {"ok": True, "result": {"agent": "codex", "origin": "probe", "models": []}}
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload).encode("utf-8"), stderr=b"")
            with patch.dict(os.environ, {"PATH": str(bindir) + os.pathsep + os.environ.get("PATH", "")}):
                resolved = shutil.which("orca") or "orca"
                self.assertEqual(Path(resolved).resolve(), wrapper.resolve())
                with patch.object(conflux_routing.subprocess, "run", fake_run):
                    conflux_routing.local_metadata("terminal", "show")
                self.assertEqual(calls[-1][0], resolved)
                with patch.object(conflux_catalog.subprocess, "run", fake_run):
                    found = conflux_catalog.discover_catalog(
                        ["codex"], cache_path=bindir / "cache.json", refresh=True, orca_bin="orca")
                self.assertEqual(calls[-1][0], resolved)
                self.assertEqual(found["codex"]["status"], "ok")

    def test_main_v2_escapes_non_ascii_and_tolerates_streams_without_reconfigure(self):
        import io
        from unittest.mock import patch
        from conflux_state import main_v2
        class FakeStdout(io.StringIO):
            def __init__(self):
                super().__init__()
                self.reconfigured = None
            def reconfigure(self, **kwargs):
                self.reconfigured = kwargs
        out, err = FakeStdout(), io.StringIO()  # StringIO has no reconfigure
        payload = {"base": {"version": 1, "rules": [{"agent": "codex", "domains": ["中文"]}]},
                   "override": {"version": 1, "rules": []}}
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
             patch.object(sys, "stdout", out), patch.object(sys, "stderr", err):
            self.assertEqual(main_v2(["merge-prefs"]), 0)
        text = out.getvalue()
        self.assertTrue(text.isascii(), text)
        self.assertEqual(json.loads(text)["rules"][0]["domains"], ["中文"])
        self.assertEqual(out.reconfigured, {"encoding": "utf-8", "errors": "replace"})
