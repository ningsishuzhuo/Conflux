import json
import tempfile
import unittest
from pathlib import Path

from conflux_adapter import write_preferences


class AtomicPreferencesTest(unittest.TestCase):
    def test_valid_write_and_invalid_version_preserves_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'preferences.json'
            original = {'version': 1, 'rules': [{'agent': 'test', 'tier': 'disabled'}]}
            write_preferences(path, original)
            self.assertEqual(json.loads(path.read_text())['rules'][0]['tier'], 'disabled')
            before = path.read_bytes()
            with self.assertRaises((ValueError, AssertionError, TypeError)):
                write_preferences(path, {'version': True, 'rules': []})
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(Path(directory).iterdir()), [path])
