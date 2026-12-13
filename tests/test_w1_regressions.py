import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from conflux_catalog import parse_orca_models, verify_candidate_catalog
from conflux_safety_monitor import agy_safety_monitor


class W1Regressions(unittest.TestCase):
    def test_catalog_alias_and_unknown_effort(self):
        data = parse_orca_models({'ok': True, 'result': {'agent': 'codex', 'models': [{'id': 'alias', 'resolvedModel': 'real'}]}})
        data['cachedAt'] = 100
        self.assertEqual(verify_candidate_catalog('codex', 'real', None, 'terminal', data, now=100), (True, 'real', None))
        self.assertEqual(verify_candidate_catalog('codex', 'alias', 'high', 'terminal', data, now=100)[2], 'efforts_unknown')

    def test_unknown_efforts_accepts_explicitly_listed_values(self):
        data = parse_orca_models({'ok': True, 'result': {'agent': 'codex', 'models': [
            {'id': 'alias', 'efforts': [{'value': 'low'}]}]}})
        data['cachedAt'] = 100
        self.assertFalse(data['models'][0]['effortsKnown'])
        self.assertEqual(verify_candidate_catalog('codex', 'alias', 'low', 'terminal', data, now=100), (True, 'alias', None))
        self.assertEqual(verify_candidate_catalog('codex', 'alias', None, 'terminal', data, now=100), (True, 'alias', None))
        self.assertEqual(verify_candidate_catalog('codex', 'alias', 'high', 'terminal', data, now=100)[2], 'efforts_unknown')

    def test_nested_log_uses_utc(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / 'nested'
            d.mkdir()
            (d / 'acp-server-20261213_test.log').write_text('I1213 04:00:00.000000 1 x] HTTP 429\n')
            now = datetime(2026, 12, 13, 5, tzinfo=timezone.utc)
            self.assertEqual(agy_safety_monitor([Path(tmp)], now, False, warn=False)['rate_limit_429'], 1)
