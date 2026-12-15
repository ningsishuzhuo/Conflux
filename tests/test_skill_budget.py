"""度量守门：热层字节预算 + 最小场景命令/手写 JSON 计数基准。

计数口径（与实跑一致，勿改口径只改基线需同步改注释）：
- 命令数 = 测试 harness 经子进程真实调用 ``conflux.py`` 的次数
  （``v2 <op>`` 每次计 1；L0 ``go`` 子命令每次计 1）。
- 手写 JSON 数 = 每条命令经 stdin 发送的手写 JSON 对象载荷数
  （``v2`` 调用每次恰发 1 个 ``json.dumps`` 对象；纯 CLI flags 调用如
  ``v2 next --project/--task/--run`` 与 ``go --spec-stdin`` 不发 JSON，计 0）。
- 1 节点只读场景走真实 ``conflux go --role research --spec-stdin``
  （fake-orca），基线 1 命令 / 0 JSON。
- 3 节点走 V3 工作流：``freeze``（1 JSON）→ ``v2 next`` 纯 flags 派发全部
  就绪节点（0 JSON）→ 再次 ``v2 next`` 由 pull 派生三条 receipt（0 JSON）
  → N1 来源化 ``accept``（1 JSON，review 节点 verdict 只读自 worker-show）。
  实测 4 命令 / 2 JSON，阈值收紧为 ≤6 命令 / ≤2 JSON。
- freeze 走真实 CLI 冻结（2.3），不使用 test_v2 的 legacy seed；
  dispatch 的 Orca 侧经本地 fake-orca 子进程替身（见 _FAKE_ORCA_SRC），
  pull 的池余额由 harness 写入可信实测文件（pool_measurements.json），
  模拟 CLI 采集、LLM 不得覆盖的实测快照。
- 本文件不 import 任何 tests.* 模块，避免两种 unittest 发现模式下导入失败。
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 热层字节基线：三文件（autonomy SKILL + dispatch SKILL + AGENTS）
# UTF-8 总字节 ≤ 6144；v2 参考 ≤ 3072。
HOT_LAYER_MAX_BYTES = 6144
V2_REF_MAX_BYTES = 3072
HOT_LAYER_FILES = (
    ".agents/skills/autonomy/SKILL.md",
    ".agents/skills/dispatch/SKILL.md",
    "AGENTS.md",
)
V2_REF_FILE = ".agents/skills/autonomy/references/v2.md"

# 场景计量基线：1 节点只读 = 单次 `conflux go`（1 命令 / 0 JSON）；
# 3 节点 V3 = freeze + 2×next + N1 accept（实测 4 命令 / 2 JSON）。
SCENARIO_1NODE_MAX_CMDS = 1
SCENARIO_1NODE_MAX_JSONS = 0
SCENARIO_3NODE_MAX_CMDS = 6
SCENARIO_3NODE_MAX_JSONS = 2

FUTURE = 4000000000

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
    " liveness='exited', body='checked\\nVERDICT: APPROVE'))))\n"
    "elif 'inbox' in args:\n"
    "    print(json.dumps(dict(ok=True, result=dict(messages=[]))))\n"
    "elif 'request-show' in args:\n"
    "    print(json.dumps(dict(ok=True, result=dict(status='absent'))))\n"
    "else:\n"
    "    print(json.dumps(dict(ok=True, result={})))\n"
)


def _fake_orca(path, source):
    """与 tests/test_dispatch.fake_orca 同语义的本地替身实现。"""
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


def _card(deps, role):
    return dict(goal="g", inputs="v1", output="o", evidence="e", risk="low",
                permission="read", deps=deps, role=role, domain="code", difficulty="M")


def _qualification(role, agent, pool, **extra):
    candidate = dict(
        route=[agent, "default", "example"], pool=pool, channel=f"ch{pool}",
        available=True, allowed=True, local=True, tools=[],
        ability=[role, "code", "M"], permissions=["read"], risks=["low"],
        cost=1, seconds=5, quality=1,
    )
    candidate.update(extra)
    return candidate


class HotLayerBudgetTests(unittest.TestCase):
    def test_hot_layer_bytes_within_budget(self):
        sizes = {name: len((ROOT / name).read_bytes()) for name in HOT_LAYER_FILES}
        total = sum(sizes.values())
        detail = "\n".join(f"  {name}: {size} bytes" for name, size in sizes.items())
        self.assertLessEqual(
            total, HOT_LAYER_MAX_BYTES,
            f"热层总字节 {total} 超上限 {HOT_LAYER_MAX_BYTES}"
            f"（超 {(total - HOT_LAYER_MAX_BYTES)} bytes）:\n{detail}",
        )

    def test_v2_ref_bytes_within_budget(self):
        size = len((ROOT / V2_REF_FILE).read_bytes())
        self.assertLessEqual(
            size, V2_REF_MAX_BYTES,
            f"{V2_REF_FILE} 字节 {size} 超上限 {V2_REF_MAX_BYTES}"
            f"（超 {(size - V2_REF_MAX_BYTES)} bytes）",
        )


class ScenarioBudgetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.key = dict(project="p", task="t", run="r")
        self.cmds = 0
        self.jsons = 0
        self.ops = []
        self.spec = self.home / "spec"
        self.spec.write_text("read only", encoding="utf-8")
        cache = self.home / ".local/state/conflux/v2/catalog_cache.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        cache.write_text(json.dumps({
            f"local:{agent}": dict(
                agent=agent, environment="local", status="ok", cachedAt=now,
                models=[dict(id="example", resolvedModel="example",
                             efforts=[], effortsKnown=True)],
            )
            for agent in ("codex", "dsh")
        }), encoding="utf-8")
        # 可信实测池快照（CLI 采集口径）：next 的零 JSON 派发从此补齐余额。
        measurements = self.home / ".local/state/conflux/pool_measurements.json"
        measurements.write_text(json.dumps({
            pool: dict(balance=100, closing=0, expires=FUTURE, available=True)
            for pool in ("codex", "dsh")
        }), encoding="utf-8")
        _fake_orca(self.home / "orca", _FAKE_ORCA_SRC)
        env = dict(
            os.environ,
            HOME=str(self.home), USERPROFILE=str(self.home),
            PATH=str(self.home) + os.pathsep + os.environ.get("PATH", ""),
            CONFLUX_POLICY=str(ROOT / "policy.json"),
            CONFLUX_LEDGER=str(self.home / "ledger.jsonl"),
            CONFLUX_LAUNCH_RETRY_DELAY="0",
        )
        for name in ("CONFLUX_ROUTING", "CONFLUX_CATALOG_CACHE",
                     "ORCA_AGENT_SESSION_ID", "CONFLUX_COORD_HANDLE"):
            env.pop(name, None)
        self.env = env

    def cli(self, op, payload):
        """带 1 个手写 JSON 载荷的 v2 调用（计 1 命令 / 1 JSON）。"""
        self.assertIsInstance(payload, dict, f"{op} 载荷须为手写 JSON 对象")
        self.cmds += 1
        self.jsons += 1
        self.ops.append(op)
        proc = subprocess.run(
            [sys.executable, str(ROOT / "conflux.py"), "v2", op],
            input=json.dumps(payload), text=True, capture_output=True,
            encoding="utf-8", cwd=str(ROOT), env=self.env,
        )
        self.assertEqual(proc.returncode, 0, f"{op} 失败: {proc.stderr}")
        return proc.stdout if op == "progress" else json.loads(proc.stdout)

    def cli_flags(self, argv):
        """纯 CLI flags 调用（计 1 命令 / 0 JSON），stdout 须为 JSON 对象。"""
        self.cmds += 1
        self.ops.append(argv[1] if len(argv) > 1 else argv[0])
        proc = subprocess.run(
            [sys.executable, str(ROOT / "conflux.py"), *argv],
            input="", text=True, capture_output=True,
            encoding="utf-8", cwd=str(ROOT), env=self.env,
        )
        self.assertEqual(proc.returncode, 0, f"{argv} 失败: {proc.stderr}")
        return json.loads(proc.stdout)

    def _stored(self):
        path = self.home / ".local/state/conflux/v2/runs.json"
        data = json.loads(path.read_bytes())["data"]
        return next(s for s in data.values() if s.get("run") == self.key["run"])

    def _starts(self):
        calls = self.home / "calls"
        self.assertTrue(calls.is_file(), "dispatch 未经 fake-orca 发起 Orca 调用")
        return [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()
                if "worker-start" in line]

    def run_scenario_v3(self):
        """V3 最小闭环：freeze -> next 派发全部 -> next pull receipt -> N1 accept。"""
        # 三节点均无依赖，同时就绪；review 独立节点为 make 的 accept 提供来源。
        nodes = {
            "a": _card([], "make"),
            "b": _card([], "verify"),
            "r": _card([], "review"),
        }
        qualifications = [
            _qualification("make", "codex", "codex"),
            _qualification("verify", "dsh", "dsh", poolQualified=True),
            _qualification("review", "codex", "codex", independent=True),
        ]
        freeze = dict(
            owner="one", confirmed=True, contract="secret", nodes=nodes,
            next="review", title="demo",
            budget={"codex": 100, "dsh": 100}, coordPool="codex",
            decisions=[], qualifications=qualifications,
        )
        self.cli("freeze", self.key | freeze)
        # 第一次 next：sync 无在途尝试，随后一次派发三个就绪节点。
        first = self.cli_flags(["v2", "next", "--project", "p", "--task", "t", "--run", "r"])
        self.assertEqual([d["node"] for d in first["dispatched"]], ["a", "b", "r"])
        # 第二次 next：pull 派生三条 receipt（worker-show 已终止成功），不再派发。
        second = self.cli_flags(["v2", "next", "--project", "p", "--task", "t", "--run", "r"])
        self.assertEqual(second["dispatched"], [])
        self.assertEqual(len(second["synced"]), 3)
        stored = self._stored()
        for node_id in ("a", "b", "r"):
            attempts = stored["nodes"][node_id]["attempts"]
            self.assertEqual(len(attempts), 1, node_id)
            self.assertEqual(attempts[0]["result"], "done", node_id)
            self.assertTrue(attempts[0]["stopped"], node_id)
        self.assertEqual(stored["nodes"]["r"]["attempts"][0].get("verdict"), "APPROVE")
        self.assertEqual(stored["nodes"]["a"]["acceptance"], "pending")
        # N1 来源化 accept：只带 owner/node/state/evidence，来源为 r 的 APPROVE。
        accepted = self.cli("accept", self.key | dict(
            owner="one", node="a", state="passed", evidence="checked"))
        self.assertIn("version", accepted)
        self.assertEqual(self._stored()["nodes"]["a"]["acceptance"], "passed")
        self.assertEqual(len(self._starts()), 3, "每个 dispatch 应恰好发起一次 Orca worker-start")

    def test_one_node_readonly_scenario_within_baseline(self):
        # L0 一步派：真实调用 `conflux go`（fake-orca），1 命令 / 0 JSON。
        proc = subprocess.run(
            [sys.executable, str(ROOT / "conflux.py"), "go", "--role", "research",
             "--spec-stdin", "--cwd", str(self.home)],
            input="read only", text=True, capture_output=True, encoding="utf-8",
            cwd=str(ROOT), env=self.env,
        )
        self.cmds += 1
        self.assertEqual(proc.returncode, 0, proc.stderr)
        receipt = json.loads(proc.stdout)
        self.assertEqual(receipt["agent"], "dsh")
        self.assertTrue(receipt["dispatchId"])
        self.assertTrue(receipt["taskId"])
        self.assertEqual(len(self._starts()), 1, "go 应恰好发起一次 Orca worker-start")
        ledger = (self.home / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(ledger[-1])["agent"], "dsh")
        detail = (f"ops={'/'.join(self.ops)} cmds={self.cmds} "
                  f"jsons={self.jsons}")
        self.assertLessEqual(
            self.cmds, SCENARIO_1NODE_MAX_CMDS,
            f"1 节点命令数超基线: {detail}（上限 {SCENARIO_1NODE_MAX_CMDS}）",
        )
        self.assertLessEqual(
            self.jsons, SCENARIO_1NODE_MAX_JSONS,
            f"1 节点手写 JSON 数超基线: {detail}（上限 {SCENARIO_1NODE_MAX_JSONS}）",
        )
        self.assertGreater(self.cmds, 0, detail)

    def test_three_node_scenario_within_baseline(self):
        self.run_scenario_v3()
        detail = (f"ops={'/'.join(self.ops)} cmds={self.cmds} "
                  f"jsons={self.jsons}")
        self.assertLessEqual(
            self.cmds, SCENARIO_3NODE_MAX_CMDS,
            f"3 节点命令数超基线: {detail}（上限 {SCENARIO_3NODE_MAX_CMDS}）",
        )
        self.assertLessEqual(
            self.jsons, SCENARIO_3NODE_MAX_JSONS,
            f"3 节点手写 JSON 数超基线: {detail}（上限 {SCENARIO_3NODE_MAX_JSONS}）",
        )
        self.assertGreater(self.cmds, 0, detail)

    def test_fix_hint_missing_input_real_cli(self):
        # 管道无数据 + 短超时：真实 CLI 应报 missing_input 且附脱敏 fix= 行。
        env = dict(self.env, CONFLUX_V2_STDIN_TIMEOUT="0.2")
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "conflux.py"), "v2", "status"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", cwd=str(ROOT), env=env,
        )
        proc.wait(timeout=10)
        err = proc.stderr.read()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            stream.close()
        self.assertEqual(proc.returncode, 2, err)
        self.assertIn("reason=missing_input", err)
        fix_lines = [line for line in err.splitlines() if line.startswith("fix=")]
        self.assertTrue(fix_lines, err)
        self.assertIn("schema", fix_lines[0])
        self.assertNotIn(str(self.home), fix_lines[0])

    def test_fix_hint_lane_upgrade_real_cli(self):
        # quick 语境外写必须升级车道：reason 不变，fix= 指路 freeze+next。
        proc = subprocess.run(
            [sys.executable, str(ROOT / "conflux.py"), "v2", "quick",
             "--project", "p", "--task", "t", "--goal", "g", "--accept", "true",
             "--confirmed", "--external-write"],
            input="", text=True, capture_output=True, encoding="utf-8",
            cwd=str(ROOT), env=self.env,
        )
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("reason=lane_upgrade_required", proc.stderr)
        fix_lines = [line for line in proc.stderr.splitlines() if line.startswith("fix=")]
        self.assertTrue(fix_lines, proc.stderr)
        self.assertIn("conflux v2 freeze", fix_lines[0])
        self.assertIn("conflux v2 next", fix_lines[0])
        self.assertNotIn(str(self.home), fix_lines[0])


if __name__ == "__main__":
    unittest.main()
