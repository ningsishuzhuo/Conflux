"""T3 regression tests: slim preflight output, concurrent catalog discovery,
preflight TTL, Codex mtime pruning, AGY scan reuse and wrapper discovery."""
import json
import os
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from test_dispatch import fake_orca

NOW = '2026-11-26T10:00:00Z'
NOW_DT = datetime(2026, 11, 26, 10, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]


def add_zero_agy_sample(brain):
    transcript = brain / 'fixture/.system_generated/logs/transcript.jsonl'
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text(json.dumps(dict(type='PLANNER_RESPONSE', created_at=NOW,
                                          input_tokens=0, output_tokens=0)), encoding='utf-8')


def codex_row(stamp, total):
    return dict(timestamp=stamp, payload=dict(type='token_count', info={
        'total_token_usage': dict(input_tokens=total, output_tokens=0)}))


def fresh_entry(agent, models, ts):
    return dict(agent=agent, status='ok', cachedAt=ts, environment='local', models=models)


class CatalogSlimAndTtlTests(unittest.TestCase):
    def routes(self):
        return [dict(agent='codex', profile='p', model='m-a', billing='subscription'),
                dict(agent='codex', profile='p2', model='default', billing='subscription')]

    def catalog(self, ts):
        return {
            'codex': fresh_entry('codex', [
                dict(id='m-a', resolvedModel='m-a', label='A', efforts=['high'],
                     chatEfforts=[], effortsKnown=True, defaultEffort='high'),
                dict(id='unlisted-1', label='U1', efforts=[]),
                dict(id='unlisted-2', label='U2', efforts=[]),
            ], ts),
            'claude': fresh_entry('claude', [dict(id='unlisted-3', label='U3', efforts=[])], ts),
        }

    def test_intersect_defaults_to_unlisted_count(self):
        from conflux_catalog import intersect_policy
        ts = int(time.time())
        result = intersect_policy(self.routes(), self.catalog(ts), now=ts)
        self.assertNotIn('discovered_unlisted', result)
        self.assertEqual(result['discovered_unlisted_count'], 3)
        self.assertEqual(len(result['verified']), 1)
        self.assertEqual(result['verified'][0]['route'], ['codex', 'p', 'm-a'])
        self.assertEqual(len(result['default_routes']), 1)
        self.assertEqual(result['missing_from_catalog'], [])

    def test_intersect_with_unlisted_expands_array(self):
        from conflux_catalog import intersect_policy
        ts = int(time.time())
        result = intersect_policy(self.routes(), self.catalog(ts), now=ts, with_unlisted=True)
        self.assertEqual(result['discovered_unlisted_count'], 3)
        self.assertEqual([m['id'] for m in result['discovered_unlisted']],
                         ['unlisted-1', 'unlisted-2', 'unlisted-3'])
        self.assertTrue(all(m['authorized'] is False for m in result['discovered_unlisted']))
        self.assertEqual(len(result['verified']), 1)

    def test_preflight_ttl_aligned_with_default_300_and_explicit_ttl_still_works(self):
        from conflux_catalog import (DEFAULT_TTL, PREFLIGHT_TTL, intersect_policy,
                                     is_entry_fresh, verify_candidate_catalog)
        self.assertEqual(PREFLIGHT_TTL, DEFAULT_TTL)
        self.assertEqual(DEFAULT_TTL, 300)
        ts = int(time.time())
        entry = fresh_entry('codex', [dict(id='m-a', resolvedModel='m-a', efforts=['high'],
                                           chatEfforts=[], effortsKnown=True,
                                           defaultEffort='high')], ts - 600)
        aged = {'codex': entry}
        with patch.dict(os.environ, {}, clear=True):
            preflight = intersect_policy(self.routes(), aged, now=ts)
            self.assertEqual(preflight['verified'], [])
            self.assertEqual(preflight['missing_from_catalog'][0]['reason'], 'catalog_expired')
            ok, _, reason = verify_candidate_catalog('codex', 'm-a', 'high', 'terminal', entry, now=ts)
            self.assertFalse(ok)
            self.assertEqual(reason, 'catalog_expired')
            self.assertFalse(is_entry_fresh(entry, agent='codex', now=ts)[0])
            self.assertTrue(is_entry_fresh(entry, agent='codex', now=ts, ttl=1800)[0])
        with patch.dict(os.environ, {'CONFLUX_CATALOG_TTL': '10'}):
            env_intersect = intersect_policy(self.routes(), aged, now=ts)
            self.assertEqual(env_intersect['verified'], [])
            self.assertEqual(env_intersect['missing_from_catalog'][0]['reason'], 'catalog_expired')

    def test_discover_catalog_concurrent_ordered_and_cached(self):
        from conflux_catalog import discover_catalog
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            calls = root / 'calls'
            orca = fake_orca(root / 'orca', f"""
import json, os, pathlib, sys, time
agent = sys.argv[sys.argv.index('--agent') + 1]
time.sleep(0.5)
markers = pathlib.Path({str(calls)!r})
markers.mkdir(exist_ok=True)
name = agent + '-' + str(os.getpid()) + '-' + str(time.time_ns())
(markers / name).write_text(agent + '\\n', encoding='utf-8')
print(json.dumps({{'ok': True, 'result': {{'agent': agent, 'origin': 'fake',
      'models': [{{'id': 'm-' + agent, 'isDefault': True}}]}}}}))
""")
            agents = ['alpha', 'beta', 'gamma', 'delta']
            cache = root / 'cache.json'
            start = time.perf_counter()
            result = discover_catalog(agents, cache_path=cache, orca_bin=str(orca))
            elapsed = time.perf_counter() - start
            self.assertEqual(list(result), agents)
            for agent in agents:
                self.assertEqual(result[agent]['status'], 'ok', result[agent])
                self.assertEqual(result[agent]['models'][0]['id'], f'm-{agent}')
            called = [path.read_text(encoding='utf-8').strip() for path in calls.iterdir()]
            self.assertEqual(set(called), set(agents))
            # Serial execution would take >= 4 * 0.5s = 2.0s of sleep alone.
            self.assertLess(elapsed, 1.4)
            again = discover_catalog(agents, cache_path=cache, orca_bin=str(orca))
            self.assertEqual(list(again), agents)
            self.assertEqual(len(list(calls.iterdir())), 4)


class TokenGatePerfTests(unittest.TestCase):
    def fixtures(self, root):
        brain, logs, sessions = (root / name for name in ('brain', 'logs', 'sessions'))
        for path in (brain, logs, sessions):
            path.mkdir(parents=True, exist_ok=True)
        add_zero_agy_sample(brain)
        return brain, logs, sessions

    def test_token_gate_defaults_to_dir_counts(self):
        from conflux_token_gate import token_gate
        from conflux_usage import utc
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            brain, logs, sessions = self.fixtures(Path(temp))
            (sessions / 's.jsonl').write_text(json.dumps(codex_row(NOW, 10)) + '\n', encoding='utf-8')
            result = token_gate([brain], [logs], sessions, NOW_DT, utc)
            self.assertNotIn('agy_brain_dirs', result)
            self.assertNotIn('agy_log_dirs', result)
            self.assertEqual(result['agy_brain_dirs_count'], 1)
            self.assertEqual(result['agy_log_dirs_count'], 1)
            self.assertTrue(result['agy_allowed_next'])
            self.assertIn('agy_coordinator', result)
            self.assertIn('agy_safety_monitor', result)
            debug = token_gate([brain], [logs], sessions, NOW_DT, utc, debug_sources=True)
            self.assertEqual(debug['agy_brain_dirs'], [str(brain.resolve())])
            self.assertEqual(debug['agy_log_dirs'], [str(logs.resolve())])
            self.assertEqual(debug['agy_brain_dirs_count'], 1)
            self.assertEqual(debug['agy_log_dirs_count'], 1)

    def test_codex_sessions_pruned_by_mtime_when_prune_old(self):
        from conflux_token_gate import session_tokens, token_gate
        from conflux_usage import utc
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            brain, logs, sessions = self.fixtures(root)
            old = sessions / 'old.jsonl'
            old.write_text('\n'.join(json.dumps(r) for r in (
                codex_row('2026-11-26T04:00:00Z', 100), codex_row(NOW, 200))) + '\n', encoding='utf-8')
            old_ts = (NOW_DT - timedelta(hours=6)).timestamp()
            os.utime(old, (old_ts, old_ts))
            fresh = sessions / 'fresh.jsonl'
            fresh.write_text(json.dumps(codex_row(NOW, 10)) + '\n', encoding='utf-8')
            fresh_ts = NOW_DT.timestamp()
            os.utime(fresh, (fresh_ts, fresh_ts))
            self.assertEqual(session_tokens(old, NOW_DT, utc), 100)
            self.assertEqual(session_tokens(old, NOW_DT, utc, prune_old=True), 0)
            self.assertEqual(
                token_gate([brain], [logs], sessions, NOW_DT, utc, prune_old=False)['codex_non_cache_tokens'], 110)
            self.assertEqual(
                token_gate([brain], [logs], sessions, NOW_DT, utc, prune_old=True)['codex_non_cache_tokens'], 10)


class UsageReuseTests(unittest.TestCase):
    def test_usage_reuses_token_gate_results_and_debug_sources_flag(self):
        from conflux_usage import usage
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            brain, logs, sessions = (root / name for name in ('brain', 'logs', 'sessions'))
            for path in (brain, logs, sessions):
                path.mkdir()
            add_zero_agy_sample(brain)
            (sessions / 's.jsonl').write_text(json.dumps(codex_row(NOW, 10)) + '\n', encoding='utf-8')
            (logs / 'acp-server-20261126_090000-1.log').write_text(
                'I1126 09:59:00.000000 42 monitor.go:861] LLM Monitor sonar: Calling LLM (model: sonar)\n' * 5,
                encoding='utf-8')
            ledger = root / 'ledger'
            base = ['--ledger', str(ledger), '--now', NOW,
                    '--agy-brain-dir', str(brain), '--agy-log-dir', str(logs),
                    '--codex-sessions-dir', str(sessions)]
            out, err = StringIO(), StringIO()
            with patch('conflux_usage.agy_coordinator', side_effect=AssertionError('agy rescan')), \
                 patch('conflux_usage.agy_safety_monitor', side_effect=AssertionError('agy rescan')), \
                 redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(usage(base), 0)
            data = json.loads(out.getvalue())
            self.assertEqual(data['agy_coordinator']['non_cache_tokens'], 0)
            self.assertEqual(data['agy_safety_monitor']['stage3_calls'], 5)
            self.assertEqual(err.getvalue().count('AGY safety monitor'), 1)
            self.assertEqual(data['agy_brain_dirs_count'], 1)
            self.assertEqual(data['agy_log_dirs_count'], 1)
            self.assertNotIn('agy_brain_dirs', data)
            self.assertNotIn('agy_log_dirs', data)
            out2, err2 = StringIO(), StringIO()
            with redirect_stdout(out2), redirect_stderr(err2):
                self.assertEqual(usage([*base, '--debug-sources']), 0)
            debug = json.loads(out2.getvalue())
            self.assertEqual(debug['agy_brain_dirs'], [str(brain.resolve())])
            self.assertEqual(debug['agy_log_dirs'], [str(logs.resolve())])

    def test_bin_wrapper_has_no_windows_sources_subprocess(self):
        text = (ROOT / 'bin/conflux').read_text(encoding='utf-8')
        self.assertNotIn('windows_sources', text)
        self.assertNotIn('from conflux_token_gate import', text)


if __name__ == '__main__':
    unittest.main()
