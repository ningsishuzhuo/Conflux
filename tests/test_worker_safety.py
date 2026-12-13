import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from conflux_adapter import load_preferences, match_preference, merge_preferences, validate_preferences
from conflux_token_gate import windows_sources
from argparse import Namespace


class WorkerSafetyTests(unittest.TestCase):
    def test_request_cannot_replace_local_disabled_rule(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'preferences.json'
            path.write_text(json.dumps({'version': 1, 'rules': [{'agent': 'codex', 'tier': 'disabled'}]}))
            with patch.dict(os.environ, {'CONFLUX_PREFERENCES': str(path)}):
                prefs = load_preferences({'preferences': {'version': 1, 'rules': [{'agent': 'codex', 'tier': 'normal'}]}})
            self.assertEqual(match_preference(prefs, 'codex', 'm', None, 'make', 'code')['tier'], 'disabled')

    def test_merge_preserves_local_restrictions(self):
        for tier in ("disabled", "restricted", "avoid"):
            with self.subTest(tier=tier):
                base = {"version": 1, "rules": [{"agent": "codex", "tier": tier}]}
                extra = {"version": 1, "rules": [{"agent": "codex", "tier": "normal"}]}
                merged = merge_preferences(base, extra)
                self.assertEqual(match_preference(merged, "codex", "m", None, "make", "code")["tier"], tier)

    def test_preferences_reject_boolean_version(self):
        with self.assertRaises(ValueError):
            validate_preferences({"version": True, "rules": []})

    def test_discovery_includes_orca_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'Library/Application Support/orca/agy-sessions/a/brain'
            root.mkdir(parents=True)
            args = Namespace(agy_brain_dir=[], agy_log_dir=[], codex_sessions_dir=None)
            with patch('pathlib.Path.home', return_value=Path(tmp)), patch.dict(os.environ, {}, clear=True):
                windows_sources(args)
            self.assertIn(root, args.agy_brain_dir)
