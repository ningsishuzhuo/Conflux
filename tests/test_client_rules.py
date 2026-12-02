import json
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
SKILL = ".agents/skills/dispatch/SKILL.md"
RELEASE = ".agents/skills/dispatch/references/release-handoff.md"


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
        self.assertLessEqual(len(content.splitlines()), 24)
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
            "小修", "中等", "发版", "冻结后协调者不得自行降档", "初筛转红",
            "多退出路径", "异步竞态", "JSON `null`", "类型边界",
            "跨 2 处及以上文档与代码", "禁止 `write_file`", "最多 1 次 shell",
            "≤10 行", ">10 行", "DSH 初筛文件保存实测输出",
            "内联同一快照的 DSH 实测证据", "并行审查结论暂定",
            "DSH 缺证据或转红均不得验收", "AGY 一律以内联 `worker_done` 回报交付（≤10 行）",
            "不安排独立审查须在冻结确认单写明原因", "实施者自检与实测均通过后",
            "由协调者按需保存详情",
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
                self.assertRegex(
                    content,
                    r"涉及不可逆外写（push/PR/发版等）、权限与安全边界、付费闸门或核心规则大改"
                    r"时至少为中等，不得归为小修或跳过独立审查。实际发版须走发版档。",
                )
                for term in common:
                    self.assertIn(term, content)
                self.assertRegex(content, r"先判熔断[^\n]*立即 `gate-create` 停机"
                                 r"[^\n]*不自动升级派单[^\n]*"
                                 + r"[^\n]*".join(fuse_conditions)
                                 )
                fuse = content.index("先判熔断")
                route = content.index("中等及以上未触发熔断时")
                self.assertLess(fuse, route)
                self.assertRegex(content, r"默认由 AGY 只读语义审查.*仅用 `read_file`"
                                           r".*`agy_allowed_next: true`.*2 × AGY_calls < Codex_calls"
                                           r".*任一额度条件不满足时回退独立新上下文 Codex.*记录回退原因")
                self.assertRegex(content, r"`codex_calls < 3` 自动回退独立新上下文 Codex 并记录原因")
                self.assertIn("`codex_calls >= 3`", content)
                self.assertRegex(content, r"AGY 给出 `REQUEST_CHANGES` 且需复核时"
                                           r".*独立新上下文 Codex")
        self.assertLessEqual(len((ROOT / checklist).read_text(encoding="utf-8").splitlines()), 50)
        self.assertIn(f"[审查清单]({checklist})", (ROOT / "README.md").read_text(encoding="utf-8"))

    def test_global_boundaries_have_one_source(self):
        content = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        for term in ("不分冻结前后", "联网检索", "读 ≥4 业务文件", "跑业务命令", "首步一律派 DSH"):
            self.assertIn(term, content.splitlines()[0])
        self.assertIn("协调者全局反越权红线（不分冻结前后，Codex/AGY 通用）",
                      content.splitlines()[0])
        self.assertIn("直接用 `read_file` 读取 ≤3 个已知文件", content.splitlines()[0])
        for term in ("AGY 负责日常需求对话、打磨期协调与只读语义审查",
                     "原 AGY 停止", "Codex 负责执行期协调", "≥80000 token", "handoff_recommended=true",
                     "先交接再派单", "交接/发版时再读冷层"):
            self.assertIn(term, content)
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
            ),
            RELEASE: (
                "# <Title>", "ID: <id>", "Run: <run>", "Task: <task>",
                "Dispatch: <dispatch>", "Next: <next>",
            ),
            ".agents/skills/autonomy/references/edge-cases.md": (
                "原样报告命令与报错", "禁止跨工作区翻源码", "执行前必二次确认",
                "里程碑切新会话交接", "达到 80K 上下文阈值",
                "指定 `--session` 时看该会话，否则看 `max_turn_context_tokens`",
                "同一问题连续 2 次无收敛", "发布并核验 6 行 handoff",
                "<id>-notes.md", "确认可读", "可复制的新会话续跑首句",
            ),
        }
        for name, terms in contracts.items():
            content = (ROOT / name).read_text(encoding="utf-8")
            for term in terms:
                with self.subTest(name=name, term=term):
                    self.assertIn(term, content)
        self.assertNotIn("/" + "compact", content)

    def test_native_clients_use_a_dedicated_anchor(self):
        for name in (SKILL, ".agents/skills/autonomy/SKILL.md", "README.md"):
            with self.subTest(name=name):
                content = (ROOT / name).read_text(encoding="utf-8")
                self.assertIn("显式传专用 `--from <handle>`", content)
                self.assertIn("conflux wait", content)
                if name in (SKILL, "README.md"):
                    worktree = '"path:<dir>"' if name == "README.md" else "path:<dir>"
                    self.assertIn(f'orca terminal create --worktree {worktree} --title "conflux-coord" '
                                  '--environment local --json', content)
                    self.assertIn("result.terminal.handle", content)
                self.assertNotRegex(content, r"\$\{?ORCA_(?:SESSION|TERMINAL_HANDLE)\b")
                self.assertNotRegex(content, r"原生(?:外部)?客户端(?:(?!\n\s*\n)[\s\S])*?省略\s*`?--from\b")

    def test_readme_matches_install_and_coordination_contract(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for term in ("≤3", "≥4", ".gemini/skills/conflux-dispatch",
                     ".gemini/skills/conflux-autonomy", "./install.sh --check",
                     "~/.gemini/antigravity/brain", "路径分隔符",
                     "handoff_recommended", "80000", "friction"):
            self.assertIn(term, readme)
        self.assertNotIn("/" + "compact", readme)
        for name in (SKILL, "README.md"):
            content = (ROOT / name).read_text(encoding="utf-8")
            self.assertNotRegex(content, r"(?m)conflux wait[^\n]*\s&\s*$")

    def test_paid_gate_and_polishing_friction(self):
        agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("协调者主动提议或表意模糊时经 gate 确认。", agents)
        release = (ROOT / RELEASE).read_text(encoding="utf-8")
        self.assertRegex(release, r"(?m)^- evolve .*打磨期.*friction.*用户.*确认")

    def test_dispatch_cold_layer_and_terminal_lifecycle(self):
        dispatch = (ROOT / SKILL).read_text(encoding="utf-8")
        cold = ROOT / RELEASE
        self.assertIn(cold.relative_to((ROOT / SKILL).parent).as_posix(), dispatch)
        self.assertTrue(cold.is_file())
        release = cold.read_text(encoding="utf-8")
        self.assertLessEqual(len(release.splitlines()), 50)
        for term in ("orca agent launch --agent codex --worktree active --focus --prompt",
                     "orca worktree create --name <name> --no-parent --agent codex --activate --prompt",
                     "无 `--prompt-file`", "绝对路径", "禁用 heredoc",
                     "`journaled` 或 `handed-to-terminal`", "原 AGY 停止"):
            self.assertIn(term, release)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for term in ("协调者（AGY）", "执行期协调者（Codex）", "Orca 一步全交接",
                     "--session <id>", "non_cache_tokens", "session_contexts",
                     "session_context_tokens", "handoff_recommended"):
            self.assertIn(term, readme)
        for command in ("orca orchestration worker-release", "conflux handoff publish",
                        "conflux handoff verify", "conflux evolve record",
                        "conflux evolve list", "conflux evolve resolve"):
            self.assertIn(command, release)
            self.assertNotIn(command, dispatch)
        self.assertNotIn("worker-release", dispatch)
        self.assertNotIn("收尾先对所有 Dispatch", dispatch)
        for content in (release, (ROOT / "README.md").read_text(encoding="utf-8")):
            self.assertRegex(content, r"收尾时先核对[^。\n]*worker-release[^。\n]*再[^。\n]*orca terminal close")
            self.assertIn("异常中断时按 `conflux-coord` 标题", content)
        edge = ROOT / ".agents/skills/autonomy/references/edge-cases.md"
        for content in (release, edge.read_text(encoding="utf-8")):
            for term in ("约 2 分钟", "提前回收", "保留终端", "worker-read"):
                self.assertIn(term, content)
        lifecycle = edge.read_text(encoding="utf-8")
        for term in ("orca orchestration worker-show --dispatch <id> --full --json",
                     '回执为 `mode: "terminal"`', '回执为 `mode: "structured"`',
                     "一次性 45s timer", "TimerCondition: any",
                     "orca terminal read --terminal <handle> --screen",
                     "`429`、`5xx` 或 `retrying` 立即执行下节 API 重试止损",
                     "observation.agentWait", "worker.stage: input_accepted",
                     "worker.state", "worker.lastError", "worker.effects"):
            self.assertIn(term, lifecycle)
        self.assertRegex(lifecycle, r"observation\.agentWait.*仅人能回答.*立即 `gate-create`"
                                    r".*协调者向用户确认.*`worker-stop`.*停止自动等待")
        self.assertRegex(lifecycle, r"已确认运行.*由原生消息唤醒，禁止轮询或重设 timer")
        self.assertRegex(lifecycle, r"状态不明，当场仅复查一次 .*仍不明即 `gate-create`")
        self.assertRegex(lifecycle, r"`worker.state` 为 `failed` 且 .*明确证明任务输入未提交")
