import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import conflux_evolve


CLI = Path(__file__).resolve().parents[1] / "bin" / ("conflux.cmd" if os.name == "nt" else "conflux")


class EvolutionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)

    def cli(self, action, *args, success=True, use_dir=True, env_dir=None):
        env = dict(os.environ, PYTHONUTF8="1", CONFLUX_EVOLUTION_DIR=str(env_dir or self.directory))
        options = ["--dir", str(self.directory)] if use_dir else []
        result = subprocess.run(
            [str(CLI), "evolve", action, *options, *args],
            capture_output=True, encoding="utf-8", env=env,
        )
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertEqual(result.returncode, 2, result.stderr)
        return result.stdout

    def test_empty_list(self):
        self.assertEqual(json.loads(self.cli("list", "--json")), {"events": [], "proposals": []})
        self.assertEqual(list(self.directory.iterdir()), [])
        missing = self.directory / "missing"
        self.cli("list", "--json", use_dir=False, env_dir=missing)
        self.assertFalse(missing.exists())

    def record(self, project="p", run="r1", category="rework", target="review",
               impact="修订清单", **kwargs):
        return self.cli("record", "--project", project, "--run-id", run,
                        "--category", category, "--target", target,
                        "--symptom", "结果遗漏", "--root-cause", "清单缺项",
                        "--impact", impact, **kwargs)

    def listed(self, *args):
        return json.loads(self.cli("list", "--json", *args))

    def test_invalid_category(self):
        self.record(category="invalid", success=False)
        self.assertEqual(self.listed()["events"], [])

    def test_list_preserves_state_when_lock_is_missing(self):
        self.record(category="gate_block")
        expected = self.listed()
        self.assertEqual(len(expected["events"]), 1)
        self.assertEqual(len(expected["proposals"]), 1)
        lock = self.directory / ".lock"
        lock.unlink()
        self.assertEqual(self.listed(), expected)
        self.assertFalse(lock.exists())

    def test_duplicate_does_not_add_event_or_replace_impact(self):
        self.assertEqual(self.record(category="gate_block").strip(), "recorded")
        self.assertEqual(self.record(category="gate_block", impact="替换").strip(), "duplicate")
        data = self.listed()
        self.assertEqual(len(data["events"]), 1)
        self.assertNotIn("替换", data["proposals"][0]["markdown"])

    def test_blank_impact_does_not_create_or_update_proposal(self):
        self.record(category="gate_block", impact="  ")
        self.assertEqual(len(self.listed()["events"]), 1)
        self.assertEqual(self.listed()["proposals"], [])
        self.record(run="r2", category="gate_block")
        original = self.listed()["proposals"]
        self.record(run="r3", category="gate_block", impact="")
        self.assertEqual(self.listed()["proposals"], original)

    def test_cross_project_threshold_and_update(self):
        self.record()
        self.assertEqual(self.listed()["proposals"], [])
        self.record(project="q")
        proposal, = self.listed()["proposals"]
        self.record(project="x", impact="新增影响")
        updated, = self.listed()["proposals"]
        self.assertEqual(updated["id"], proposal["id"])
        self.assertIn("新增影响", updated["markdown"])
        markdown = (self.directory / "proposals" / (updated["id"] + ".md")).read_bytes()
        self.assertTrue(markdown.endswith(b"\n"))
        self.assertNotIn(b"\r", markdown)

    def test_target_normalizes_legacy_events_and_duplicates(self):
        self.record(target="AGENTS.md")
        path = self.directory / "events.jsonl"
        event, = self.listed()["events"]
        event["target"] = "./AGENTS.md"
        path.write_text(json.dumps(event) + "\n", encoding="utf-8")
        self.assertEqual(self.record(target=r" .\.\AGENTS.md ").strip(), "duplicate")
        self.record(project="q", target="AGENTS.md")
        data = self.listed()
        self.assertEqual(len(data["events"]), 2)
        proposal, = data["proposals"]
        self.assertEqual(proposal["target"], "AGENTS.md")

    def test_target_normalization_is_idempotent_on_replay(self):
        args = dict(target="./ foo", category="gate_block", impact="i")
        normalized = conflux_evolve.normalize_target(args["target"])
        self.assertEqual(normalized, conflux_evolve.normalize_target(normalized))
        self.assertEqual(self.record(**args).strip(), "recorded")
        proposals = self.listed()["proposals"]
        self.assertEqual(len(proposals), 1)
        self.assertEqual(self.record(**args).strip(), "duplicate")
        data = self.listed()
        self.assertEqual(len(data["events"]), 1)
        self.assertEqual(data["proposals"], proposals)

    def test_blank_and_dot_targets_are_rejected(self):
        for target in ("./ ", " . "):
            with self.subTest(target=target):
                self.assertEqual(conflux_evolve.normalize_target(target), "")
                self.record(target=target, success=False)
        self.assertEqual(self.listed()["events"], [])

    def test_rejected_proposal_preserves_content_and_records_new_event(self):
        self.record(category="gate_block")
        proposal, = self.listed()["proposals"]
        self.cli("resolve", "--id", proposal["id"], "--status", "rejected")
        rejected, = self.listed()["proposals"]
        self.record(category="gate_block", run="r2", impact="新事件")
        data = self.listed()
        self.assertEqual(data["proposals"], [rejected])
        self.assertEqual([event["run_id"] for event in data["events"]], ["r1", "r2"])

    def test_friction_uses_standard_proposal_thresholds(self):
        self.record(category="invalid", success=False)
        self.assertEqual(self.listed(), {"events": [], "proposals": []})
        for target, runs in (
            ("handoff", [("p", "r1"), ("q", "r1")]),
            ("retry", [("p", "r1"), ("p", "r2"), ("p", "r3")]),
        ):
            with self.subTest(target=target):
                for project, run in runs[:-1]:
                    self.assertEqual(self.record(project=project, run=run, category="friction",
                                                 target=target).strip(), "recorded")
                self.assertFalse(any(item["target"] == target for item in self.listed()["proposals"]))
                project, run = runs[-1]
                self.assertEqual(self.record(project=project, run=run, category="friction",
                                             target=target).strip(), "recorded")
                data = self.listed()
                self.assertEqual([(event["project"], event["run_id"], event["category"])
                                  for event in data["events"] if event["target"] == target],
                                 [(project, run, "friction") for project, run in runs])
                proposal, = [item for item in data["proposals"] if item["target"] == target]
                self.assertEqual((proposal["category"], proposal["status"]), ("friction", "open"))

    def test_same_project_threshold(self):
        self.record()
        self.record(run="r2")
        self.assertEqual(self.listed()["proposals"], [])
        self.record(run="r3")
        self.assertEqual(len(self.listed()["proposals"]), 1)

    def test_same_project_threshold_counts_distinct_legacy_runs(self):
        self.record(target="a/b")
        original, = self.listed()["events"]
        history = self.directory / "events.jsonl"
        history.write_text(
            "".join(json.dumps(dict(original, target=target)) + "\n"
                    for target in ("a//b", r"a\b")),
            encoding="utf-8",
        )
        self.record(run="r2", target="a/b")
        self.assertEqual(self.listed()["proposals"], [])
        self.record(run="r3", target="a/b")
        proposal, = self.listed()["proposals"]
        self.assertEqual(proposal["target"], "a/b")

    def test_gate_and_resolve(self):
        self.record(category="gate_block")
        first, = self.listed()["proposals"]
        self.assertEqual(first["status"], "open")
        self.cli("resolve", "--id", first["id"], "--status", "accepted")
        for target in ("release", "verify"):
            self.record(category="gate_block", target=target)
        self.assertEqual(len(self.listed("--status", "open")["proposals"]), 2)
        self.cli("resolve", "--category", "gate_block", "--status", "superseded")
        self.assertEqual(self.listed("--status", "open")["proposals"], [])
        self.assertEqual(len(self.listed("--status", "accepted")["proposals"]), 1)
        self.assertEqual(len(self.listed("--status", "superseded")["proposals"]), 2)
        self.assertEqual(len(self.listed("--status", "accepted")["events"]), 3)


    def test_blank_required_value(self):
        for target in ("  ", ".", "././", r".\."):
            self.record(target=target, success=False)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_dir_overrides_environment(self):
        other = self.directory / "other"
        self.record(category="gate_block", use_dir=False, env_dir=other)
        explicit = json.loads(self.cli("list", "--json", env_dir=other))
        self.assertEqual(explicit, {"events": [], "proposals": []})
        data = json.loads(self.cli("list", "--json", use_dir=False, env_dir=other))
        self.assertEqual(len(data["events"]), 1)
        self.assertEqual(len(data["proposals"]), 1)

    def test_failed_proposal_write_recovers_on_duplicate(self):
        write = conflux_evolve.atomic_write

        def fail_proposal(path, content):
            if path.suffix == ".md":
                raise OSError("injected proposal write failure")
            write(path, content)

        argv = ["record", "--dir", str(self.directory), "--project", "p", "--run-id", "r1",
                "--category", "gate_block", "--target", "review", "--symptom", "gap",
                "--root-cause", "omission", "--impact", "original"]
        with patch.object(conflux_evolve, "atomic_write", side_effect=fail_proposal) as atomic_write:
            with self.assertRaises(SystemExit) as error:
                conflux_evolve.evolve(argv)
        self.assertEqual(error.exception.code, 1)
        self.assertEqual(atomic_write.call_count, 2)
        self.assertEqual(len(self.listed()["events"]), 1)
        self.assertEqual(self.listed()["proposals"], [])
        self.assertEqual(self.record(category="gate_block", impact="").strip(), "duplicate")
        data = self.listed()
        self.assertEqual(len(data["events"]), 1)
        proposal, = data["proposals"]
        self.assertIn('Impact: "original"', proposal["markdown"])
        self.assertEqual(self.record(category="gate_block", impact="").strip(), "duplicate")
        self.assertEqual(self.listed(), data)
        self.cli("resolve", "--id", proposal["id"], "--status", "accepted")
        self.record(category="gate_block")
        self.assertEqual(self.listed()["proposals"][0]["status"], "accepted")
