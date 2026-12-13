import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_env import isolated_env

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipIf(sys.platform == "win32", "POSIX installer")
class InstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / "home"
        self.home.mkdir()
        shim = Path(self.temp.name) / "bin"
        shim.mkdir()
        (shim / "python3").symlink_to(sys.executable)
        self.env = dict(isolated_env(self.home),
                        PATH=f"{shim}{os.pathsep}{os.environ.get('PATH', '')}")

    def run_install(self, *args):
        return subprocess.run([str(ROOT / "install.sh"), "--skip-orca-check", *args],
                              cwd=self.temp.name, env=self.env, text=True, capture_output=True)

    def test_install_and_repeat_preserves_policy(self):
        self.assertEqual(self.run_install().returncode, 0)
        policy = self.home / ".config/conflux/policy.json"
        self.assertNotIn('"example"', policy.read_text(encoding="utf-8"))
        policy.write_text('custom policy', encoding="utf-8")
        self.assertEqual(self.run_install().returncode, 0)
        self.assertEqual(policy.read_text(encoding="utf-8"), 'custom policy')
        self.assertEqual((self.home / '.local/bin/conflux').resolve(), ROOT / 'bin/conflux')
        self.assertEqual((self.home / '.agents/skills/conflux-dispatch').resolve(), ROOT / '.agents/skills/dispatch')
        self.assertEqual((self.home / '.agents/skills/conflux-autonomy').resolve(), ROOT / '.agents/skills/autonomy')

    def test_upgrade_existing_skill_links_exposes_complete_directories(self):
        skills = self.home / ".agents/skills"
        skills.mkdir(parents=True)
        for name in ("dispatch", "autonomy"):
            source = ROOT / ".agents/skills" / name
            (skills / f"conflux-{name}").symlink_to(source, target_is_directory=True)

        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        for name, files in (
            ("dispatch", ("SKILL.md",)),
            ("autonomy", ("SKILL.md", "references/edge-cases.md",
                          "references/review-checklists.md")),
        ):
            for relative in files:
                with self.subTest(skill=name, file=relative):
                    source = ROOT / ".agents/skills" / name / relative
                    installed = skills / f"conflux-{name}" / relative
                    self.assertEqual(installed.read_bytes(), source.read_bytes())

    def test_claude_skill_links_and_read_only_check(self):
        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        links = [self.home / ".claude/skills" / f"conflux-{name}"
                 for name in ("dispatch", "autonomy")]
        for link, name in zip(links, ("dispatch", "autonomy")):
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), ROOT / ".agents/skills" / name)

        before = [link.lstat().st_mtime_ns for link in links]
        result = self.run_install("--check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([link.lstat().st_mtime_ns for link in links], before)
        links[0].unlink()
        result = self.run_install("--check")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(str(links[0]), result.stderr)
        self.assertFalse(links[0].is_symlink())

    def test_antigravity_desktop_links_and_drift(self):
        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in ("dispatch", "autonomy"):
            link = self.home / ".gemini/config/skills" / f"conflux-{name}"
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), ROOT / ".agents/skills" / name)
        snapshot = lambda: {p: p.lstat().st_mtime_ns for p in self.home.rglob("*")}
        before = snapshot()
        self.assertEqual(self.run_install("--check").returncode, 0)
        self.assertEqual(snapshot(), before)
        old = self.home / ".cc-switch/skills/conflux-autonomy"
        old.mkdir(parents=True)
        link.unlink()
        link.symlink_to(old)
        before = snapshot()
        result = self.run_install("--check")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(str(link), result.stderr)
        self.assertIn("./install.sh", result.stderr)
        self.assertEqual(snapshot(), before)

    def test_dry_run_writes_nothing(self):
        self.assertEqual(self.run_install('--dry-run').returncode, 0)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_check_accepts_direct_and_chained_links(self):
        self.assertEqual(self.run_install().returncode, 0)
        result = self.run_install("--check")
        self.assertEqual(result.returncode, 0, result.stderr)

        for name in ("dispatch", "autonomy"):
            path = self.home / ".gemini/skills" / f"conflux-{name}"
            self.assertTrue(path.is_symlink())
            self.assertEqual(path.resolve(), ROOT / ".agents/skills" / name)
            path.unlink()
            path.symlink_to(f"../../.agents/skills/conflux-{name}")
        for args in (("--check",), ()):
            result = self.run_install(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(path.readlink(), Path("../../.agents/skills/conflux-autonomy"))

    def test_check_rejects_missing_drifted_and_copied_skill_without_writes(self):
        def snapshot(home):
            entries = {}
            for path in (home, *home.rglob("*")):
                metadata = path.lstat()
                # Resolving links and traversing directories can update access time.
                payload = (path.readlink() if path.is_symlink()
                           else path.read_bytes() if path.is_file() else None)
                entries[path] = (metadata[:7], metadata.st_mtime_ns, metadata.st_ctime_ns, payload)
            return entries

        for kind in ("missing", "drifted", "directory", "broken"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as home, \
                    patch.dict(self.env, HOME=home, USERPROFILE=home):
                installed = self.run_install()
                self.assertEqual(installed.returncode, 0, installed.stderr)
                path = Path(home) / ".gemini/skills/conflux-dispatch"
                path.unlink()
                if kind == "drifted":
                    path.symlink_to(ROOT / ".agents/skills/autonomy")
                elif kind == "directory":
                    path.mkdir()
                    (path / "SKILL.md").write_bytes((ROOT / ".agents/skills/dispatch/SKILL.md").read_bytes())
                elif kind == "broken":
                    path.symlink_to(Path(home) / "missing")
                before = snapshot(Path(home))
                result = self.run_install("--check")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(str(path), result.stderr)
                self.assertEqual(snapshot(Path(home)), before)

    def test_python_version_gate_and_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            shim = Path(directory)
            dirname = shutil.which("dirname")
            if dirname is None:
                self.fail("dirname is required to test the installer")
            (shim / "dirname").symlink_to(dirname)
            old_python = shim / "python3"
            old_python.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            old_python.chmod(0o755)
            with patch.dict(self.env, PATH=directory):
                result = self.run_install("--dry-run")
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, "需要 Python 3.10 或更新版本。\n")
                for candidate in ("python3.12", "python3.14"):
                    fallback = shim / candidate
                    fallback.symlink_to(sys.executable)
                    for bare_present in (True, False):
                        with self.subTest(candidate=candidate, bare_present=bare_present):
                            if bare_present:
                                old_python.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
                                old_python.chmod(0o755)
                            else:
                                old_python.unlink()
                            result = self.run_install("--dry-run")
                            self.assertEqual(result.returncode, 0, result.stderr)
                    fallback.unlink()

    def test_check_on_empty_home_writes_nothing(self):
        self.assertNotEqual(self.run_install("--check").returncode, 0)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_conflicts_are_preserved(self):
        for relative in ('.local/bin/conflux', '.agents/skills/conflux-dispatch', '.agents/skills/conflux-autonomy',
                         '.gemini/skills/conflux-dispatch', '.gemini/skills/conflux-autonomy',
                         '.claude/skills/conflux-dispatch', '.claude/skills/conflux-autonomy'):
            for kind in ('file', 'link'):
                with self.subTest(relative=relative, kind=kind), tempfile.TemporaryDirectory() as tmp:
                    self.env['HOME'] = tmp
                    self.env['USERPROFILE'] = tmp
                    path = Path(tmp) / relative
                    path.parent.mkdir(parents=True)
                    if kind == 'file':
                        path.write_text('keep', encoding="utf-8")
                    else:
                        path.symlink_to('/nonexistent/other')
                    self.assertNotEqual(self.run_install().returncode, 0)
                    self.assertTrue(path.is_symlink() if kind == 'link' else path.read_text(encoding="utf-8") == 'keep')
                    self.assertFalse((Path(tmp) / '.config').exists())
