"""客户端规则守门（瘦身版）。

口径：结构/链接/字节行数守卫为主；全文守卫仅保留三条硬红线——
付费授权（用户显式授权最高优先级）、禁宿主内置隐藏 subagent、
审写分离。skills 中出现的 ``conflux`` 命令须与真实 CLI 的
子命令/flag 一致（经 ``conflux.py <cmd> --help`` 核验）。
"""
import json
import re
import shlex
import subprocess
import sys
import unittest
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / ".agents/skills"
AUTONOMY = SKILLS / "autonomy/SKILL.md"
DISPATCH = SKILLS / "dispatch/SKILL.md"
V2 = SKILLS / "autonomy/references/v2.md"
AUTH_RULES = SKILLS / "autonomy/references/authoritative-rules.md"

# 热层行数/字节上限（与 test_skill_budget 的总字节口径互补）
BYTE_LINE_CAPS = {
    AUTONOMY: (28, 4096),
    DISPATCH: (20, 2048),
    V2: (30, 3072),
    AUTH_RULES: (70, 8192),
}


def _read(path):
    return path.read_text(encoding="utf-8")


def _slug(heading):
    """GitHub 风格标题锚：小写、去标点/反引号、空格转连字符。"""
    out = []
    for ch in heading.strip().lower():
        if ch.isalnum() or ch in "-_":
            out.append(ch)
        elif ch == " ":
            out.append("-")
    return "".join(out)


def _heading_slugs(text):
    slugs = set()
    for line in text.splitlines():
        m = re.match(r"#{1,6}\s+(.*\S)\s*$", line)
        if m:
            slugs.add(_slug(m.group(1)))
    return slugs


def _cli_invocations(text):
    """从代码块行与反引号片段中抽取 conflux 调用：路径元组 -> flag 集合。"""
    found = {}

    def add(fragment):
        try:
            tokens = shlex.split(fragment)
        except ValueError:
            tokens = fragment.split()
        if not tokens or tokens[0] != "conflux":
            return
        parts = []
        for tok in tokens[1:]:
            if tok.startswith("-") or "<" in tok or "=" in tok or "$" in tok:
                break
            parts.append(tok)
        flags = {t for t in tokens[1:] if t.startswith("--")}
        found.setdefault(tuple(parts), set()).update(flags)

    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("conflux "):
            add(stripped)
    for span in re.findall(r"`([^`\n]+)`", text):
        if span.startswith("conflux "):
            add(span)
    return found


class ClientRulesTests(unittest.TestCase):
    # ---- 结构守卫：元数据、条目链接、字节行数 ----

    def test_skill_metadata_and_reference_links(self):
        for name in ("autonomy", "dispatch"):
            entry = SKILLS / name / "SKILL.md"
            _, metadata, body = _read(entry).split("---", 2)
            fields = dict(line.split(": ", 1) for line in metadata.strip().splitlines())
            self.assertEqual(fields["name"], f"conflux-{name}")
            self.assertTrue(json.loads(fields["description"]).strip())
            self.assertTrue(body.strip())

    def test_thin_entry_points(self):
        for name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
            source = _read(ROOT / name)
            for skill in ("autonomy", "dispatch"):
                self.assertIn(f".agents/skills/{skill}/SKILL.md", source, name)
            if name != "AGENTS.md":
                self.assertIn("@./AGENTS.md", source.splitlines()[:10], name)

    def test_hot_files_byte_line_budgets(self):
        for path, (max_lines, max_bytes) in BYTE_LINE_CAPS.items():
            data = path.read_bytes()
            self.assertLessEqual(data.count(b"\n") + 1, max_lines, str(path))
            self.assertLessEqual(len(data), max_bytes, str(path))

    def test_markdown_links_resolve(self):
        for path in SKILLS.rglob("*.md"):
            text = _read(path)
            for target in re.findall(r"\]\(([^)\s]+)\)", text):
                if target.startswith(("http://", "https://", "mailto:")):
                    continue
                dest, _, anchor = target.partition("#")
                resolved = path.parent / dest if dest else path
                self.assertTrue(resolved.is_file(), (path, target))
                if anchor and SKILLS in resolved.resolve().parents:
                    self.assertIn(unquote(anchor), _heading_slugs(_read(resolved)), (path, target))
            for link in re.findall(r"`(references/[^)`]+)`", text):
                self.assertTrue((path.parent / link).is_file(), (path, link))

    # ---- autonomy：零 JSON 三命令内联置顶、进度去重至 v2 ----

    def test_autonomy_inlines_zero_json_trio_at_top(self):
        text = _read(AUTONOMY)
        block = re.search(r"```sh\n(.*?)```", text, re.S)
        self.assertIsNotNone(block, "autonomy 顶部应有 sh 命令块")
        invocations = _cli_invocations(block.group(1))
        self.assertEqual(set(invocations), {("go",), ("v2", "quick"), ("v2", "next")})
        self.assertLess(block.start(), text.index("协调者直读"), "三命令块应在正文规则之前")
        for entry in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
            self.assertNotIn(entry, text)

    def test_progress_visualization_deduplicated_to_v2(self):
        autonomy = _read(AUTONOMY)
        for marker in ("ORCA_CHAT_SCRATCH_DIR", "orca-chat-visuals"):
            self.assertNotIn(marker, autonomy)
        self.assertIn("references/v2.md#progress", autonomy)
        v2 = _read(V2)
        self.assertRegex(v2, r"(?m)^## progress$")
        self.assertIn("conflux v2 progress", v2)
        self.assertRegex(_read(AUTH_RULES), r"(?m)^## 信息可视化分层$")

    # ---- authoritative-rules：置顶目录覆盖全部章节 ----

    def test_authoritative_rules_toc_covers_sections(self):
        text = _read(AUTH_RULES)
        lines = text.splitlines()
        toc = "\n".join(lines[:5])
        toc_anchors = set(re.findall(r"\]\(#([^)]+)\)", toc))
        section_slugs = {
            _slug(m.group(1))
            for line in lines
            if (m := re.match(r"##\s+(.*\S)\s*$", line))
        }
        self.assertTrue(section_slugs, "未解析到 ## 章节")
        self.assertLessEqual(section_slugs - toc_anchors, set(),
                             f"目录缺少章节: {sorted(section_slugs - toc_anchors)}")
        self.assertIn("授权决策矩阵", toc)

    # ---- dispatch：瘦壳——去 CLI 自洽细节，留四段 spec 与 worker_done ----

    def test_dispatch_thin_shell_contract(self):
        dispatch = _read(DISPATCH)
        for stale in ("costWeight", "N=3", "--environment"):
            self.assertNotIn(stale, dispatch)
        self.assertIn("四段", dispatch)
        for section in ("目标", "范围", "验收", "汇报上限"):
            self.assertIn(section, dispatch)
        for token in ("worker_done", "--outcome succeeded", "--outcome failed"):
            self.assertIn(token, dispatch)
        self.assertNotIn("orca-chat-visuals", dispatch)

    # ---- 硬红线全文守卫（仅此三组保留全文断言） ----

    def test_hard_redline_paid_user_directive(self):
        for path in (AUTONOMY, AUTH_RULES, V2):
            text = _read(path)
            self.assertRegex(text, r"用户显式授权[^\n]{0,40}最高优先级", str(path))
            for token in ("userDirective", "disabled", "账本"):
                self.assertIn(token, text, str(path))
        for path in (AUTONOMY, AUTH_RULES):
            text = _read(path)
            for token in ("Antigravity Opus", "--user-directive", "--authorize-paid"):
                self.assertIn(token, text, str(path))

    def test_hard_redline_no_hidden_subagent(self):
        for path in (ROOT / "AGENTS.md", AUTONOMY):
            text = _read(path)
            self.assertIn("未经用户显式许可，禁止在用户不可见处启动任何宿主内置 subagent", text, str(path))
            self.assertIn("所有委派一律经 Conflux 统一选路派出用户可见的 worker", text, str(path))

    def test_hard_redline_review_write_separation(self):
        for path in (AUTONOMY, AUTH_RULES, V2):
            self.assertIn("审写分离", _read(path), str(path))
        self.assertIn("独立审查禁协调会话兼任", _read(AUTONOMY))

    # ---- 协调者头部数值/模型意见的结构性下限 ----

    def test_autonomy_header_opening_limits(self):
        text = _read(AUTONOMY)
        self.assertRegex(text, r"直读 ≤\d+")
        self.assertIn("git status", text)
        for token in ("采纳", "不采纳"):
            self.assertIn(token, text)

    def test_no_legacy_hardbindings(self):
        for path in (ROOT / "AGENTS.md", AUTONOMY, DISPATCH, V2, AUTH_RULES):
            text = _read(path)
            self.assertNotIn("优先 Codex", text, str(path))
            self.assertNotIn("转 Codex", text, str(path))

    # ---- CLI 一致性：skills 中的 conflux 子命令/flag 须真实存在 ----

    def test_skill_cli_commands_match_real_cli(self):
        invocations = {}
        for path in (AUTONOMY, DISPATCH):
            for key, flags in _cli_invocations(_read(path)).items():
                invocations.setdefault(key, set()).update(flags)
        self.assertTrue(invocations, "skills 中未找到 conflux 调用")
        for parts, flags in invocations.items():
            if not parts:
                continue
            proc = subprocess.run(
                [sys.executable, str(ROOT / "conflux.py"), *parts, "--help"],
                capture_output=True, text=True, encoding="utf-8", cwd=str(ROOT), timeout=30,
            )
            self.assertEqual(proc.returncode, 0, (parts, proc.stderr))
            help_text = proc.stdout + proc.stderr
            for flag in flags:
                self.assertIn(flag, help_text, (parts, flag))

    # ---- 行为/顺序类既有守卫（非文案标记） ----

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
        source = _read(SKILLS / "dispatch/references/release-handoff.md")
        self.assertEqual(re.findall(r"`(?:#|ID:|Run:|Task:|Dispatch:|Next:) <(\w+)>`", source),
                         ["Title", "id", "run", "task", "dispatch", "next"])

    def test_gemini_hook_order(self):
        config = json.loads((ROOT / "examples/gemini-before-tool.json").read_text(encoding="utf-8"))
        orca, deny, *_ = config["hooks"]["BeforeTool"]
        self.assertIn("gemini-hook.sh", orca["hooks"][0]["command"])
        self.assertRegex("write_file", deny["matcher"])
        self.assertIn('"decision":"deny"', deny["hooks"][0]["command"])

    def test_review_references_link_authoritative_rules(self):
        for name in ("review-checklists.md", "edge-cases.md"):
            self.assertIn("authoritative-rules.md",
                          _read(SKILLS / "autonomy/references" / name), name)

    def test_native_anchor_cleanup_keeps_dispatch_order(self):
        source = _read(SKILLS / "dispatch/references/release-handoff.md")
        cleanup = next(line for line in source.splitlines() if "orca terminal close" in line)
        self.assertLess(cleanup.index("worker-release"), cleanup.index("orca terminal close"))


if __name__ == "__main__":
    unittest.main()
