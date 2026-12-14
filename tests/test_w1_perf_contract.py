import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from conflux_perf import (cell_key, cold_trial_remaining, empty_perf, load_perf,
                          record_dispatch, record_outcome, save_perf, trial_allowed)
from conflux_token_gate import token_gate
from conflux_usage import utc


class PerfContractTests(unittest.TestCase):
    def test_cold_quota_is_per_model_and_budget_is_required(self):
        p = empty_perf()
        route = dict(agent='alpha', model='real', billing='subscription')
        card = dict(risk='low', role='make')
        self.assertFalse(trial_allowed(p, card, route, 1, trial_budget=0))
        for _ in range(3):
            self.assertTrue(trial_allowed(p, card, route, 1, trial_budget=10))
            record_dispatch(p, True, 1, route)
        self.assertFalse(cold_trial_remaining(p, route))
        self.assertTrue(cold_trial_remaining(p, route, 4))
        self.assertTrue(cold_trial_remaining(p, dict(route, model='other')))
        self.assertFalse(trial_allowed(p, card, dict(route, model='other'), 8, trial_budget=10))

    def test_migration_compacts_history_and_preserves_effort_and_fields(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            key = json.dumps(['alpha', 'm', 'v', None, 'local', 'code', 'make', 'M'])
            data = dict(version=1, cells={key: {'samples': 2}}, scored_attempts={str(i): {} for i in range(4100)})
            (root / 'perf.json').write_text(json.dumps(data))
            p = load_perf(root)
            canonical = cell_key('alpha', 'm', 'v', None, 'local', 'code', 'make', 'M')
            self.assertEqual(p['cells'][canonical]['samples'], 2)
            self.assertEqual(p['cells'][canonical]['majorErrors'], 0)
            self.assertEqual(len(p['scored_attempts']), 4096)
            self.assertEqual(json.loads((root / 'perf.json').read_text())['version'], 2)
            save_perf(root, p)
            self.assertEqual(load_perf(root), p)

    def test_aliases_share_history_and_clean_sample_clears_suspension(self):
        p = empty_perf()
        card = dict(domain='code', role='make', difficulty='M')
        def attempt(alias, n):
            return dict(attempt=n, observed=dict(agent='alpha', model='real'),
                        plan=dict(requested=dict(agent='alpha', model=alias, resolvedModel='real', modelVersion='v')))
        record_outcome(p, attempt('a', '1'), card, dict(state='passed'), True)
        record_outcome(p, attempt('b', '2'), card, dict(majorError=True))
        self.assertEqual(len(p['cells']), 1)
        cell = next(iter(p['cells'].values()))
        self.assertEqual(cell['state'], 'suspended')
        record_outcome(p, attempt('b', '3'), card, dict(state='passed'), True)
        self.assertEqual(cell['majorErrors'], 0)
        self.assertEqual(cell['state'], 'reverify')
        self.assertEqual(cell['samples'], 3)

    def test_processes_serialize_read_modify_write(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            save_perf(root, empty_perf())
            script = """from pathlib import Path
import sys
from conflux_perf import perf_lock, load_perf, save_perf
root = Path(sys.argv[1])
for _ in range(15):
    with perf_lock(root):
        data = load_perf(root)
        data['total_dispatches'] += 1
        save_perf(root, data)
"""
            processes = [subprocess.Popen([sys.executable, '-c', script, str(root)], cwd=Path(__file__).resolve().parents[1]) for _ in range(4)]
            for process in processes:
                self.assertEqual(process.wait(timeout=30), 0)
            self.assertEqual(load_perf(root)['total_dispatches'], 60)

    def test_empty_agy_samples_fail_closed(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            brain, log, sessions = [root / x for x in ('brain', 'log', 'sessions')]
            for p in (brain, log, sessions): p.mkdir()
            now = datetime(2026, 11, 26, 10, tzinfo=timezone.utc)
            (sessions / 's.jsonl').write_text(json.dumps(dict(timestamp='2026-11-26T10:00:00Z', payload=dict(type='token_count', info=dict(total_token_usage=dict(input_tokens=1, output_tokens=0))))))
            result = token_gate([brain], [log], sessions, now, utc)
            self.assertFalse(result['agy_allowed_next'])
            self.assertEqual(result['agy_brain_dirs_count'], 1)
            self.assertEqual(result['agy_log_dirs_count'], 1)
            self.assertNotIn('agy_brain_dirs', result)
            self.assertEqual(token_gate([brain], [log], sessions, now, utc, debug_sources=True)['agy_brain_dirs'],
                             [str(brain.resolve())])
