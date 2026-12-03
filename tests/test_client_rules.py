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
            self.assertLessEqual(len(source.splitlines()), 12)
            for skill in ("autonomy", "dispatch"):
                self.assertIn(f".agents/skills/{skill}/SKILL.md", source)

    def test_core_workflow_is_available_without_repository_rules(self):
        hot = "\n".join(path.read_text(encoding="utf-8") for path in SKILLS.glob("*/SKILL.md"))
        for marker in ("250K", "≤6", "git status", "DSH", "Gemini", "AGY", "Codex",
                       "--authorize-paid", "scratch", "--spec-file", "worker_done"):
            self.assertIn(marker, hot)
        for marker in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
            self.assertNotIn(marker, hot)

    def test_review_default_and_agy_gate_match(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8").split("**v0.1.0**")[0]
        review = (SKILLS / "autonomy/references/review-checklists.md").read_text(encoding="utf-8")
        for source in (readme, review):
            for marker in ("agy_allowed_next", "2 × AGY_calls < Codex_calls",
                           "默认由 AGY 只读 worker", "回退独立新上下文 Codex",
                           "串行审查时，在审查单内联同一快照的 DSH 实测证据"):
                self.assertIn(marker, source)
            self.assertNotIn("恢复优先派 AGY", source)

    def test_worktree_policy_is_consistent(self):
        for path in (SKILLS / "autonomy/SKILL.md", SKILLS / "dispatch/SKILL.md",
                     SKILLS / "dispatch/references/release-handoff.md", ROOT / "README.md",
                     ROOT / "docs/design.md", ROOT / "docs/cli-contract.md"):
            source = path.read_text(encoding="utf-8")
            for marker in ("--worktree current", "--worktree new-child", "≥2 个可写 worker",
                           "未提交改动需隔离", "new-top-level", "除非用户显式要求"):
                self.assertIn(marker, source, str(path))
        handoff = (SKILLS / "dispatch/references/release-handoff.md").read_text(encoding="utf-8")
        self.assertIn("orca agent launch --agent codex --worktree active --focus", handoff)
        dispatch = (SKILLS / "dispatch/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("orca terminal create --worktree path:<dir>", dispatch)

    def test_coordinator_limits_appear_at_both_entry_points(self):
        for path in (ROOT / "AGENTS.md", SKILLS / "autonomy/SKILL.md"):
            header = "\n".join(path.read_text(encoding="utf-8").splitlines()[:10])
            for marker in ("≤6", "git status", "全量测试首步一律派 DSH", "Plan Mode"):
                self.assertIn(marker, header)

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
            for marker in ("/tmp", "--spec-file", "DSH", "read_file", "--reason",
                           "orchestration approve", "New messages", "lost", "worker_done",
                           "inbox", "worker-stop", "APPROVE"):
                self.assertIn(marker, source, file)

    def test_native_anchor_cleanup_keeps_dispatch_order(self):
        source = (SKILLS / "dispatch/references/release-handoff.md").read_text(encoding="utf-8")
        cleanup = next(line for line in source.splitlines() if "orca terminal close" in line)
        self.assertLess(cleanup.index("worker-release"), cleanup.index("orca terminal close"))
