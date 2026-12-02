import json
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
SKILL = ".agents/skills/dispatch/SKILL.md"


class ClientRulesTests(unittest.TestCase):
    def test_entry_points_share_rules_and_skill(self):
        for name, limit in (("AGENTS.md", 28), ("CLAUDE.md", 12), ("GEMINI.md", 12)):
            with self.subTest(name=name):
                path = ROOT / name
                self.assertTrue(path.is_file(), name)
                content = path.read_text(encoding="utf-8")
                self.assertLessEqual(len(content.splitlines()), limit)
                self.assertIn(SKILL, content)
                if name != "AGENTS.md":
                    self.assertIn("AGENTS.md", content)
                else:
                    self.assertIn("orchestration", content)

    def test_dispatch_skill_frontmatter(self):
        path = ROOT / SKILL
        self.assertTrue(path.is_file(), SKILL)
        content = path.read_text(encoding="utf-8")
        self.assertLessEqual(len(content.splitlines()), 28)
        header = re.match(r"\A---\n(.*?)\n---\n", content, re.S)
        self.assertIsNotNone(header)
        self.assertRegex(header[1], r"(?m)^name: conflux-dispatch$")
        self.assertRegex(header[1], r'(?m)^description: "派发 Orca worker、[^"\n]+按需加载。"$')

    def test_autonomy_skill_entry_and_contract(self):
        path = ".agents/skills/autonomy/SKILL.md"
        self.assertIn(path, (ROOT / "AGENTS.md").read_text(encoding="utf-8"))
        content = (ROOT / path).read_text(encoding="utf-8")
        self.assertLessEqual(len(content.splitlines()), 28)
        self.assertRegex(content, r"(?m)^name: conflux-autonomy$")
        for name in ("review-checklists.md", "edge-cases.md"):
            relative = f"references/{name}"
            self.assertIn(relative, content)
            reference = (ROOT / path).parent / relative
            lines = reference.read_text(encoding="utf-8").splitlines()
            self.assertTrue(lines)
            self.assertLessEqual(len(lines), 50)
        for term in ("读取成功后才继续", "停止相关动作并报告", "禁止 schedule", "阻塞轮询",
                     "dispatchId", "messageId", "worker_done", "gate-create"):
            self.assertIn(term, content)

        self.assertRegex(content, r"(?m)^1\. .*代码、文案、PPT、科研.*显式写明"
                                  r"“独立语义审查：安排（由谁）/ 不安排（原因）”")
        self.assertRegex(content, r"(?m)^3\. .*DSH 客观初筛.*冻结契约约定的独立语义审查"
                                  r".*审写分离.*DSH 初筛不可替代独立语义审查")
        self.assertRegex(content, r"(?m)^6\. .*收尾和发布 handoff 前核对"
                                  r"独立语义审查已按冻结契约完成或已记录不安排原因")

    def test_semantic_review_tiers_match_readme(self):
        checklist = ".agents/skills/autonomy/references/review-checklists.md"
        common = (
            "默认", "独立新上下文 Codex", "多退出路径", "异步竞态",
            "外部输入", "JSON `null`", "类型边界", "跨 2 处及以上",
            "文档与代码", "不可逆外部写", "权限/安全边界", "付费闸门",
            "核心规则大改", "免再请示",
        )
        fuse_conditions = (
            "触及红线", "同一指纹连续 2 次未消", "已修指纹复现",
            "旧指纹连续 2 轮未净减少", "用尽总返工预算仍未通过",
        )
        edge_cases = (ROOT / checklist).with_name("edge-cases.md").read_text(encoding="utf-8")
        self.assertRegex(edge_cases, r"立即 `gate-create`[^\n]*"
                         + r"[^\n]*".join(fuse_conditions))
        for name in (checklist, "README.md"):
            with self.subTest(name=name):
                content = (ROOT / name).read_text(encoding="utf-8")
                for term in common:
                    self.assertIn(term, content)
                self.assertRegex(content, r"先判熔断[^\n]*立即 `gate-create` 停机"
                                 r"[^\n]*不自动升级派单[^\n]*"
                                 + r"[^\n]*".join(fuse_conditions)
                                 + r"[^\n]*未触发熔断时[^\n]*(?:\n- )?未触发熔断时，仅当 `conflux usage`")
                self.assertRegex(content, r"Codex 审改 2 轮未触发熔断但仍有残余硬伤"
                                 r"[^\n]*自动升级只读 AGY")
                self.assertRegex(content, r"仅当 `conflux usage`.*`agy_allowed_next: true`"
                                           r".*且.*自动升级只读 AGY.*仅用 `read_file`")
                self.assertRegex(content, r"`agy_allowed_next: false`.*回退.*独立新上下文 Codex"
                                           r".*记录回退原因")
        self.assertLessEqual(len((ROOT / checklist).read_text(encoding="utf-8").splitlines()), 50)
        self.assertIn(f"[审查清单]({checklist})", (ROOT / "README.md").read_text(encoding="utf-8"))

    def test_global_boundaries_have_one_source(self):
        content = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        for term in ("不分冻结前后", "联网检索", "读 ≥4 业务文件", "跑业务命令", "首步一律派 DSH"):
            self.assertIn(term, content.splitlines()[0])
        self.assertIn("协调者全局反越权红线（不分冻结前后，Codex/AGY 通用）",
                      content.splitlines()[0])
        self.assertIn("直接用 `read_file` 读取 ≤3 个已知文件", content.splitlines()[0])
        self.assertIn("协调者（Codex 或 AGY）", content)
        for term in ("硬隔离", "辅助检测", "软约束", "-s read-only -a never",
                     "间接写", "免二次确认", "--authorize-paid"):
            self.assertIn(term, content)
            for client in ("CLAUDE.md", "GEMINI.md", SKILL):
                if client == SKILL and term == "--authorize-paid":
                    continue
                self.assertNotIn(term, (ROOT / client).read_text(encoding="utf-8"))

    def test_gemini_keeps_orca_hook_and_appends_deny_hook(self):
        path = ROOT / "examples/gemini-before-tool.json"
        self.assertTrue(path.is_file(), path.name)
        entries = json.loads(path.read_text(encoding="utf-8"))["hooks"]["BeforeTool"]
        self.assertIsInstance(entries, list)
        orca = [i for i, entry in enumerate(entries)
                if any("gemini-hook.sh" in hook["command"] for hook in entry["hooks"])]
        deny = [i for i, entry in enumerate(entries)
                if "write_file" in entry["matcher"] and any(
                    '{"decision":"deny","reason":"read-only"}' in hook["command"]
                    for hook in entry["hooks"])]
        self.assertTrue(orca and deny and orca[0] < deny[0])

    def test_frozen_execution_boundaries(self):
        contracts = {
            "AGENTS.md": (
                "policy", "CLI `--help`", "scratch", "禁止跨工作区读取无关文件",
                "外部工具源码", "未覆盖报错即停机报告", "四项契约无悬空项",
                "用户明示拍板", "按你的下一步来做", "/conflux-autonomy",
                "零状态改动", "git fetch/pull/switch", "自查业务源码",
                "git push", "PR/Issue", "Refs", "Closes", "发版",
                "唯一默认值与执行归属", "执行前必二次确认", "参数或目标变化时重批",
            ),
            ".agents/skills/autonomy/SKILL.md": (
                "零状态改动", "git fetch/pull/switch", "仍先出草案",
                "外部工具未覆盖报错", "外部写未决项", "冻结契约内已拍板的收尾动作",
            ),
            SKILL: (
                "Orca 托管会话或终端内省略", "--spec-file",
                "会话 scratch 或临时目录", "禁写入未冻结的业务仓库", "阶段、权限边界",
                "# <Title>", "ID: <id>", "Run: <run>", "Task: <task>",
                "Dispatch: <dispatch>", "Next: <next>",
            ),
            ".agents/skills/autonomy/references/edge-cases.md": (
                "原样报告命令与报错", "禁止跨工作区翻源码", "执行前必二次确认",
                "里程碑切新会话交接", "max_turn_context_tokens >= 80000",
                "同一问题连续 2 次无收敛", "发布并核验 6 行 handoff",
                "<id>-notes.md", "确认可读", "可复制的新会话续跑首句",
            ),
        }
        for name, terms in contracts.items():
            content = (ROOT / name).read_text(encoding="utf-8")
            for term in terms:
                with self.subTest(name=name, term=term):
                    self.assertIn(term, content)
        self.assertNotIn("/compact", content)

    def test_native_clients_use_a_dedicated_anchor(self):
        for name in (SKILL, ".agents/skills/autonomy/SKILL.md", "README.md"):
            with self.subTest(name=name):
                content = (ROOT / name).read_text(encoding="utf-8")
                self.assertIn("显式传专用 `--from <handle>`", content)
                self.assertIn("conflux wait", content)
                self.assertRegex(content, r"收尾[^。\n]*worker-release[^。\n]*再[^。\n]*orca terminal close")
                if name in (SKILL, "README.md"):
                    worktree = '"path:<dir>"' if name == "README.md" else "path:<dir>"
                    self.assertIn(f'orca terminal create --worktree {worktree} --title "conflux-coord" '
                                  '--environment local --json', content)
                    self.assertIn("result.terminal.handle", content)
                    self.assertIn("orca terminal close --terminal <handle> --environment local --json", content)
                    self.assertIn("异常中断时按 `conflux-coord` 标题", content)
                self.assertNotRegex(content, r"\$\{?ORCA_(?:SESSION|TERMINAL_HANDLE)\b")
                self.assertNotRegex(content, r"原生(?:外部)?客户端(?:(?!\n\s*\n)[\s\S])*?省略\s*`?--from\b")

    def test_readme_matches_install_and_coordination_contract(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for term in ("≤3", "≥4", ".gemini/skills/conflux-dispatch",
                     ".gemini/skills/conflux-autonomy", "./install.sh --check",
                     "~/.gemini/antigravity/brain", "路径分隔符",
                     "handoff_recommended", "80000", "friction"):
            self.assertIn(term, readme)
        self.assertNotIn("/compact", readme)
        for name in (SKILL, "README.md"):
            content = (ROOT / name).read_text(encoding="utf-8")
            self.assertNotRegex(content, r"(?m)conflux wait[^\n]*\s&\s*$")

    def test_paid_gate_and_polishing_friction(self):
        agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("协调者主动提议或表意模糊时经 gate 确认。", agents)
        dispatch = (ROOT / SKILL).read_text(encoding="utf-8")
        self.assertRegex(dispatch, r"(?m)^- evolve .*打磨期.*friction.*用户.*确认")
