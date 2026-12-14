import json
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / ".agents/skills"


class ClientRulesTests(unittest.TestCase):
    def test_skill_metadata_and_reference_links(self):
        for name in ("autonomy", "dispatch"):
            directory = SKILLS / name
            entry = directory / "SKILL.md"
            _, metadata, body = entry.read_text(encoding="utf-8").split("---", 2)
            fields = dict(line.split(": ", 1) for line in metadata.strip().splitlines())
            self.assertEqual(fields["name"], f"conflux-{name}")
            self.assertTrue(json.loads(fields["description"]).strip())
            self.assertTrue(body.strip())
            for path in (entry, *directory.glob("references/*.md")):
                for link in re.findall(r"(?:\]\(|`)(references/[^)#`\s]+)", path.read_text(encoding="utf-8")):
                    self.assertTrue((path.parent / link).is_file(), (path, link))

    def test_thin_entry_points(self):
        for name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
            source = (ROOT / name).read_text(encoding="utf-8")
            if name != "AGENTS.md":
                self.assertIn("红线", source)
            for skill in ("autonomy", "dispatch"):
                self.assertIn(f".agents/skills/{skill}/SKILL.md", source)

    def test_core_workflow_is_available_without_repository_rules(self):
        hot = "\n".join(path.read_text(encoding="utf-8") for path in SKILLS.glob("*/SKILL.md"))
        for marker in ("min(模型实际可用窗口, 可使用最高档)", "git status", "DSH", "Gemini", "AGY", "Codex",
                       "--authorize-paid", "scratch", "--spec-file", "worker_done"):
            self.assertIn(marker, hot)
        for marker in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
            self.assertNotIn(marker, hot)

    def test_authoritative_rules_and_references(self):
        source = (SKILLS / "autonomy/references/authoritative-rules.md").read_text(encoding="utf-8")
        for marker in ("--worktree current", "--worktree new-child", "≥2 个可写 worker", "未提交改动需隔离", "new-top-level", "--no-parent", "live worker", "agy_allowed_next: true", "agy_non_cache_tokens < codex_non_cache_tokens", "rate_limit_429 == 0", "Codex 为零", "独立新上下文合格候选", "--spec-file", "worker-stop", "APPROVE", "v2 dispatch", "preferences.json", "model: default", "paid"):
            self.assertIn(marker, source)
        for path in (SKILLS / "autonomy/SKILL.md", SKILLS / "dispatch/SKILL.md", SKILLS / "dispatch/references/release-handoff.md", ROOT / "README.md", ROOT / "docs/design.md", ROOT / "docs/cli-contract.md"):
            self.assertIn("authoritative-rules.md", path.read_text(encoding="utf-8"), str(path))

    def test_dispatch_and_scope_rules(self):
        dispatch = (SKILLS / "dispatch/SKILL.md").read_text(encoding="utf-8")
        for marker in ("--outcome succeeded", "--outcome failed", "[partial|permission|env|test_fail]", "1 个闭环子目标", "dispatch:<id>", "resumable", "conflux wait", "ledger.jsonl", "friction.md"):
            self.assertIn(marker, dispatch)
        edge = (SKILLS / "autonomy/references/edge-cases.md").read_text(encoding="utf-8")
        for marker in ("Review Scope Freeze", "禁止单方面扩项", "pending_frictions", "./install.sh --check"):
            self.assertIn(marker, edge)

    def test_coordinator_limits_at_all_entry_points(self):
        for path in (ROOT / "AGENTS.md", ROOT / "CLAUDE.md", ROOT / "GEMINI.md",
                     SKILLS / "autonomy/SKILL.md"):
            header = "\n".join(path.read_text(encoding="utf-8").splitlines()[:10])
            if path.name in ("GEMINI.md", "CLAUDE.md"):
                self.assertIn("@./AGENTS.md", header.splitlines())
                self.assertNotIn("超过 1 条即委派", header)
                header = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
            if path.name != "CLAUDE.md":
                self.assertIn("控制面命令（`conflux`、`orca orchestration`）不计入", header)
            for marker in ("≤6", "git status", "控制面命令（`conflux`、`orca orchestration`）不计入",
                           "全量测试首步一律经 Conflux 统一选路派 `dsh`", "Plan Mode",
                           "系统或应用私有文件", "外部工具源码", "先问用户",
                           "Conflux 统一选路", "preferences.json"):
                self.assertIn(marker, header, str(path))
        for path in (ROOT / "AGENTS.md", SKILLS / "autonomy/SKILL.md"):
            source = path.read_text(encoding="utf-8")
            for marker in ("未经用户显式许可，禁止在用户不可见处启动任何宿主内置 subagent",
                           "所有委派一律经 Conflux 统一选路派出用户可见的 worker"):
                self.assertIn(marker, source, str(path))

    def test_explicit_user_directive_has_highest_priority(self):
        targets = [
            SKILLS / "autonomy/SKILL.md",
            SKILLS / "autonomy/references/authoritative-rules.md",
            SKILLS / "autonomy/references/v2.md",
            ROOT / "docs/cli-contract.md",
            ROOT / "README.md",
        ]
        for path in targets:
            source = path.read_text(encoding="utf-8")
            for marker in ("用户显式授权", "userDirective", "disabled", "账本"):
                self.assertIn(marker, source, str(path))
        for path in (SKILLS / "autonomy/SKILL.md", SKILLS / "autonomy/references/authoritative-rules.md"):
            source = path.read_text(encoding="utf-8")
            for marker in ("最高优先级", "Antigravity Opus", "dsh", "avoid", "restricted", "AGY 5h", "--user-directive"):
                self.assertIn(marker, source, str(path))

    def test_information_visualization_is_layered(self):
        for path in (SKILLS / "autonomy/SKILL.md", SKILLS / "autonomy/references/v2.md",
                     SKILLS / "autonomy/references/authoritative-rules.md"):
            source = path.read_text(encoding="utf-8")
            for marker in ("一眼看懂", "嵌套圆点列表", "A → B → [C ‖ D] → E", "Markdown 表格",
                           "ORCA_CHAT_SCRATCH_DIR", "orca-chat-visuals", "聊天气泡内联富媒体", "额外 `.md` 展示文件"):
                self.assertIn(marker, source, str(path))

    def test_independent_model_advice_review(self):
        for name in ("SKILL.md", "references/review-checklists.md"):
            source = (SKILLS / "autonomy" / name).read_text(encoding="utf-8")
            for marker in ("原样附和", "无依据全盘否定", "事实与当前约束", "独立判断",
                           "向用户明示", "采纳 / 收敛后采纳 / 不采纳及理由"):
                self.assertIn(marker, source, name)

    def test_feedback_and_dispatch_contract(self):
        for name in ("autonomy/SKILL.md", "dispatch/SKILL.md", "autonomy/references/v2.md"):
            source = (SKILLS / name).read_text(encoding="utf-8")
            for marker in ("conflux v2 progress", "禁止生成额外展示文件"):
                self.assertIn(marker, source, name)
            if name == "dispatch/SKILL.md":
                self.assertNotIn("orca-chat-visuals", source)
            elif name.endswith("SKILL.md"):
                self.assertIn("references/v2.md#progress", source)
            else:
                for marker in ("纯文本 Markdown 表格直接贴对话", "orca-chat-visuals", ".html", "1–2 个 spec"):
                    self.assertIn(marker, source, name)
        dispatch = (SKILLS / "dispatch/SKILL.md").read_text(encoding="utf-8")
        for op in ("preflight", "dispatch", "progress"):
            self.assertIn(f"conflux v2 {op} --input", dispatch)
        for marker in ("默认 ≤10 行，独立审查 ≤20 行", "ask/reply", "外部无人锚点", "costWeight", "N=3", "继承父会话权限"):
            self.assertIn(marker, dispatch)

    def test_no_legacy_model_hardbindings(self):
        legacy = ("同分优先 Codex", "平局优先 Codex",
                  "AGY 极轻全程协调", "主力执行者（Codex）", "单次 DSH 派单",
                  "优先安排 AGY 审查", "回退独立 Codex", "含糊或失败转 Codex",
                  "工作区脏时转 Codex", "确认停止后直转 Codex")
        targets = [
            ROOT / "AGENTS.md",
            SKILLS / "autonomy/SKILL.md",
            SKILLS / "dispatch/SKILL.md",
            SKILLS / "autonomy/references/v2.md",
            SKILLS / "autonomy/references/authoritative-rules.md",
            ROOT / "docs/design.md",
            ROOT / "docs/cli-contract.md",
            ROOT / "docs/adr/0002-thin-cli-billing-and-5h-quota.md",
            ROOT / "docs/friction-log.md",
            ROOT / "README.md",
        ]
        for path in targets:
            text = path.read_text(encoding="utf-8")
            for phrase in legacy:
                self.assertNotIn(phrase, text, f"{path}: {phrase}")

    def test_antigravity_claude_routes_require_paid(self):
        from conflux_policy import requires_paid
        self.assertTrue(requires_paid("antigravity", "claude-opus-4-6"))
        self.assertTrue(requires_paid("claude", "default"))
        self.assertFalse(requires_paid("codex", "gpt-6.1-terra"))
        policy = json.loads((ROOT / "policy.json").read_text(encoding="utf-8"))
        for route in policy["routes"]:
            model = route["model"].lower()
            if route["agent"] == "antigravity" and ("claude" in model or "opus" in model):
                self.assertEqual(route["billing"], "paid", route)

    def test_handoff_fields(self):
        source = (SKILLS / "dispatch/references/release-handoff.md").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"`(?:#|ID:|Run:|Task:|Dispatch:|Next:) <(\w+)>`", source),
                         ["Title", "id", "run", "task", "dispatch", "next"])

    def test_gemini_hook_order(self):
        config = json.loads((ROOT / "examples/gemini-before-tool.json").read_text(encoding="utf-8"))
        orca, deny, *_ = config["hooks"]["BeforeTool"]
        self.assertIn("gemini-hook.sh", orca["hooks"][0]["command"])
        self.assertRegex("write_file", deny["matcher"])
        self.assertIn('"decision":"deny"', deny["hooks"][0]["command"])

    def test_read_only_review_and_approval_artifact(self):
        for file in ("review-checklists.md", "edge-cases.md"):
            source = (SKILLS / "autonomy/references" / file).read_text(encoding="utf-8")
            self.assertIn("authoritative-rules.md", source)

    def test_native_anchor_cleanup_keeps_dispatch_order(self):
        source = (SKILLS / "dispatch/references/release-handoff.md").read_text(encoding="utf-8")
        cleanup = next(line for line in source.splitlines() if "orca terminal close" in line)
        self.assertLess(cleanup.index("worker-release"), cleanup.index("orca terminal close"))
