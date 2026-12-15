import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from test_env import isolated_env
from test_dispatch import fake_orca

CLI = Path(__file__).resolve().parents[1] / 'conflux.py'
NOW = '2026-11-26T10:00:00Z'

def add_zero_agy_sample(brain):
    transcript = brain / 'fixture/.system_generated/logs/transcript.jsonl'
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text(json.dumps(dict(type='PLANNER_RESPONSE', created_at=NOW,
                                          input_tokens=0, output_tokens=0)), encoding='utf-8')


class TokenGateTests(unittest.TestCase):
    def test_gate_uses_non_cached_tokens(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ('brain', 'logs', 'sessions'):
                (root / name).mkdir()
            add_zero_agy_sample(root / 'brain')
            (root / 'sessions' / 'session.jsonl').write_text(json.dumps({
                'timestamp': NOW, 'payload': {'type': 'token_count', 'info': {
                    'total_token_usage': {'input_tokens': 100, 'cached_input_tokens': 60,
                                          'output_tokens': 10}}}}) + '\n', encoding="utf-8")
            policy = root / 'policy'
            policy.write_text(json.dumps({'routes': [{'agent': 'antigravity', 'profile': 'p',
                'model': 'm', 'billing': 'subscription', 'keep_open_default': False}]}), encoding="utf-8")
            cache_path = root / ".local/state/conflux/v2/catalog_cache.json"
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps({
                "local:antigravity": dict(
                    agent="antigravity", environment="local", status="ok",
                    cachedAt=int(time.time()),
                    models=[dict(id="m", resolvedModel="m", efforts=[], effortsKnown=True)])
            }), encoding="utf-8")
            orca = fake_orca(root / 'orca',
                "from pathlib import Path\n"
                "Path('called').touch()\n"
                "print('{\"dispatchId\":\"x\"}')\n")
            result = subprocess.run([sys.executable, str(CLI), 'dispatch', '--policy', str(policy),
                '--ledger', str(root / 'ledger'), '--agent', 'antigravity', '--profile', 'p',
                '--model', 'm', '--cwd', temp, '--now', NOW, '--orca-bin', str(orca),
                '--agy-brain-dir', str(root / 'brain'), '--agy-log-dir', str(root / 'logs'),
                '--codex-sessions-dir', str(root / 'sessions')], capture_output=True, text=True, env=isolated_env(root))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((root / 'called').exists())
            (root / 'called').unlink()
            transcript = root / 'brain/a/.system_generated/logs/transcript.jsonl'
            transcript.parent.mkdir(parents=True)
            transcript.write_text(json.dumps({'type': 'PLANNER_RESPONSE', 'created_at': NOW,
                                              'input_tokens': 50, 'output_tokens': 0}), encoding="utf-8")
            blocked = subprocess.run(result.args, capture_output=True, text=True, env=isolated_env(root))
            self.assertEqual(blocked.returncode, 2, blocked.stderr)
            self.assertFalse((root / 'called').exists())
            for value in (None, -1, 'bad', True):
                transcript.write_text(json.dumps({'type': 'PLANNER_RESPONSE', 'created_at': NOW,
                                                   'input_tokens': value, 'output_tokens': 0}), encoding="utf-8")
                blocked = subprocess.run(result.args, capture_output=True, text=True, env=isolated_env(root))
                self.assertEqual(blocked.returncode, 2, blocked.stderr)
                self.assertFalse((root / 'called').exists())
            for content in ('{broken', 'null', json.dumps({'type': 'PLANNER_RESPONSE', 'created_at': NOW, 'output_tokens': 0}), json.dumps({'type': 'PLANNER_RESPONSE', 'created_at': NOW, 'input_tokens': 0}), json.dumps({'type': 'PLANNER_RESPONSE', 'created_at': None, 'input_tokens': 0, 'output_tokens': 0})):
                transcript.write_text(content, encoding="utf-8")
                blocked = subprocess.run(result.args, capture_output=True, text=True, env=isolated_env(root))
                self.assertEqual(blocked.returncode, 2, blocked.stderr)
                self.assertFalse((root / 'called').exists())
            transcript.write_text(json.dumps({'type': 'PLANNER_RESPONSE', 'created_at': NOW,
                                               'input_tokens': 1, 'output_tokens': 0}), encoding="utf-8")
            (root / 'logs/acp-server-20261126_090000-1.log').write_text(
                'I1126 09:59:00.000000 44 errorreport.go:282] HTTP 429 RESOURCE_EXHAUSTED\n', encoding="utf-8")
            blocked = subprocess.run(result.args, capture_output=True, text=True, env=isolated_env(root))
            self.assertEqual(blocked.returncode, 2, blocked.stderr)
            self.assertFalse((root / 'called').exists())

    def test_counter_boundaries_and_corruption(self):
        from datetime import datetime, timezone
        from conflux_token_gate import session_tokens
        from conflux_usage import utc
        now = datetime(2026, 11, 26, 10, tzinfo=timezone.utc)
        def event(ts, i, c, o):
            return {'timestamp': ts, 'payload': {'type': 'token_count', 'info':
                    {'total_token_usage': {'input_tokens': i, 'cached_input_tokens': c, 'output_tokens': o}}}}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'session.jsonl'
            baseline = event('2026-11-26T05:00:00Z', 100, 50, 10)
            current = event(NOW, 200, 120, 20)
            path.write_text('\n'.join(json.dumps(x) for x in (baseline, current, current)), encoding="utf-8")
            self.assertEqual(session_tokens(path, now, utc), 40)
            for content in ('null', '{bad', json.dumps(event(NOW, 2, 3, 1)),
                            json.dumps(baseline) + '\n' + json.dumps(event(NOW, 1, 0, 1))):
                path.write_text(content, encoding="utf-8")
                with self.assertRaises((ValueError, TypeError, AttributeError)):
                    session_tokens(path, now, utc)

    def test_gate_rejects_equality_429_and_missing_sources(self):
        from datetime import datetime, timezone
        from conflux_token_gate import token_gate
        from conflux_usage import utc
        now = datetime(2026, 11, 26, 10, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            brain, logs, sessions = (root / p for p in ('brain', 'logs', 'sessions'))
            for p in (brain, logs, sessions): p.mkdir()
            transcript = brain / 'a/.system_generated/logs/transcript.jsonl'
            transcript.parent.mkdir(parents=True)
            transcript.write_text(json.dumps({'type': 'PLANNER_RESPONSE', 'created_at': NOW, 'input_tokens': 30, 'output_tokens': 0}), encoding="utf-8")
            (sessions / 'one.jsonl').write_text(json.dumps({'timestamp': NOW, 'payload': {'type': 'token_count', 'info': {'total_token_usage': {'input_tokens': 50, 'output_tokens': 0}}}}), encoding="utf-8")
            result = token_gate([brain], [logs], sessions, now, utc)
            self.assertFalse(result['agy_allowed_next'])
            transcript.write_text(json.dumps({'type': 'PLANNER_RESPONSE', 'created_at': NOW, 'input_tokens': 29, 'output_tokens': 0}), encoding="utf-8")
            self.assertTrue(token_gate([brain], [logs], sessions, now, utc)['agy_allowed_next'])
            (sessions / 'one.jsonl').write_text(json.dumps({'timestamp': NOW, 'payload': {'type': 'token_count', 'info': {'total_token_usage': {'input_tokens': 0, 'output_tokens': 0}}}}), encoding="utf-8")
            self.assertFalse(token_gate([brain], [logs], sessions, now, utc)['agy_allowed_next'])
            (sessions / 'one.jsonl').write_text(json.dumps({'timestamp': NOW, 'payload': {'type': 'token_count', 'info': {'total_token_usage': {'input_tokens': 50, 'output_tokens': 0}}}}), encoding="utf-8")
            with self.assertRaises(ValueError): token_gate([brain], [logs], root / 'missing', now, utc)
            (logs / "acp-server-20261126_090000-1.log").write_text("I1126 04:00:00.000000 1 file.go:1] old\nI1126 xx:00:00.000000 1 file.go:1] damaged\nHTTP 429\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                token_gate([brain], [logs], sessions, now, utc)

    def test_strict_log_header_and_continuation_truth_table(self):
        from datetime import datetime, timedelta, timezone
        from conflux_token_gate import token_gate
        from conflux_usage import utc
        now = datetime(2026, 11, 26, 10, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            brain, logs, sessions = (root / name for name in ('brain', 'logs', 'sessions'))
            for path in (brain, logs, sessions):
                path.mkdir()
            log = logs / 'acp-server-20261126_040000-1.log'
            cases = [
                ('04:00:00', 'I1126 xx:00:00.000000 1 file.go:1] damaged\nHTTP 429', None),
                ('04:00:00', 'I1126 xx:00:00.000000 1 file.go:1 damaged\nHTTP 429', None),
                ('04:00:00', 'Ixxxx 16:00:00.000000 1 file.go:1 damaged\nHTTP 429', None),
                ('04:00:00', 'HTTP 429', 0),
                ('04:00:00', 'Error: [HTTP 429]', 0),
                ('09:00:00', 'HTTP 429', 1),
            ]
            for clock, lines, expected in cases:
                with self.subTest(clock=clock, lines=lines):
                    stamp = now - timedelta(hours=6 if clock == '04:00:00' else 1)
                    log.write_text(f"I{stamp:%m%d %H:%M:%S}.000000 1 file.go:1] event\n{lines}\n", encoding="utf-8")
                    if expected is None:
                        with self.assertRaises(ValueError):
                            token_gate([brain], [logs], sessions, now, utc)
                    else:
                        self.assertEqual(token_gate([brain], [logs], sessions, now, utc)['rate_limit_429'], expected)

    def test_multifile_null_usage_and_symlink_fail_closed(self):
        from datetime import datetime, timezone
        from conflux_token_gate import token_gate
        from conflux_usage import utc
        now = datetime(2026, 11, 26, 10, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            brain, logs, sessions = (root / name for name in ('brain', 'logs', 'sessions'))
            for path in (brain, logs, sessions):
                path.mkdir()
            add_zero_agy_sample(brain)
            for index, count in enumerate((30, 40)):
                events = [dict(timestamp=NOW, payload=dict(type='token_count', info=None)),
                          dict(timestamp=NOW, payload=dict(type='token_count', info={
                              'total_token_usage': dict(input_tokens=count, output_tokens=1)}))]
                (sessions / f'{index}.jsonl').write_text('\n'.join(map(json.dumps, events)), encoding="utf-8")
            result = token_gate([brain], [logs], sessions, now, utc)
            from unittest.mock import patch
            with patch('conflux_token_gate.os.scandir', side_effect=PermissionError('denied')):
                with self.assertRaises(PermissionError):
                    token_gate([brain], [logs], sessions, now, utc)
            self.assertEqual(result['codex_non_cache_tokens'], 72)
            self.assertTrue(result['agy_allowed_next'])
            try:
                (sessions / 'linked').symlink_to(brain, target_is_directory=True)
            except OSError:
                self.skipTest('directory symlink unavailable')
            with self.assertRaisesRegex(ValueError, 'symlinked'):
                token_gate([brain], [logs], sessions, now, utc)

    def test_scratch_symlink_and_transcript_symlink(self):
        from datetime import datetime, timezone
        from conflux_token_gate import token_gate
        from conflux_usage import utc
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            brain, logs, sessions = (root / name for name in ('brain', 'logs', 'sessions'))
            for path in (brain, logs, sessions): path.mkdir()
            add_zero_agy_sample(brain)
            (sessions / 'one.jsonl').write_text(json.dumps({'timestamp': NOW, 'payload': {'type': 'token_count', 'info': {'total_token_usage': {'input_tokens': 10, 'output_tokens': 0}}}}), encoding="utf-8")
            scratch = brain / 'a/scratch/node_modules'
            scratch.parent.mkdir(parents=True)
            try:
                scratch.symlink_to(logs, target_is_directory=True)
            except OSError:
                self.skipTest('symlinks unavailable')
            now = datetime(2026, 11, 26, 10, tzinfo=timezone.utc)
            self.assertTrue(token_gate([brain], [logs], sessions, now, utc)['agy_allowed_next'])
            transcript = brain / 'a/.system_generated/logs/transcript.jsonl'
            transcript.parent.mkdir(parents=True)
            transcript.symlink_to(sessions / 'one.jsonl')
            with self.assertRaisesRegex(ValueError, 'symlinked'):
                token_gate([brain], [logs], sessions, now, utc)

    def test_symlinked_roots_and_data_files_fail_closed(self):
        from datetime import datetime, timezone
        from conflux_token_gate import token_gate
        from conflux_usage import utc
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            brain, logs, sessions = (root / name for name in ('brain', 'logs', 'sessions'))
            for path in (brain, logs, sessions): path.mkdir()
            data = root / 'outside.jsonl'
            data.write_text(json.dumps({'timestamp': NOW, 'payload': {'type': 'token_count', 'info': {'total_token_usage': {'input_tokens': 10, 'output_tokens': 0}}}}), encoding="utf-8")
            now = datetime(2026, 11, 26, 10, tzinfo=timezone.utc)
            try:
                for directory in (brain, logs, sessions):
                    link = root / (directory.name + '-link')
                    link.symlink_to(directory, target_is_directory=True)
                    args = [brain, logs, sessions]
                    args[args.index(directory)] = link
                    with self.subTest(directory=directory), self.assertRaisesRegex(ValueError, 'symlinked'):
                        token_gate([args[0]], [args[1]], args[2], now, utc)
                for link in (sessions / 'one.jsonl', logs / 'acp-server-20261126_090000-1.log'):
                    link.symlink_to(data)
                    with self.subTest(file=link), self.assertRaisesRegex(ValueError, 'symlinked'):
                        token_gate([brain], [logs], sessions, now, utc)
                    link.unlink()
            except OSError as error:
                self.skipTest(f'symlinks unavailable: {error}')

    def test_parent_symlinks_fail_closed_and_system_tmp_works(self):
        from datetime import datetime, timezone
        from conflux_token_gate import token_gate
        from conflux_usage import utc
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            brain, logs, sessions = (root / name for name in ('brain', 'logs', 'sessions'))
            for path in (brain, logs, sessions): path.mkdir()
            add_zero_agy_sample(brain)
            (sessions / 'one.jsonl').write_text(json.dumps({'timestamp': NOW, 'payload': {'type': 'token_count', 'info': {'total_token_usage': {'input_tokens': 10, 'output_tokens': 0}}}}), encoding="utf-8")
            now = datetime(2026, 11, 26, 10, tzinfo=timezone.utc)
            self.assertTrue(token_gate([brain], [logs], sessions, now, utc)['agy_allowed_next'])
            alias = root / 'alias'
            try:
                alias.symlink_to(root, target_is_directory=True)
            except OSError as error:
                self.skipTest(f'symlinks unavailable: {error}')
            try:
                for directory in (brain, logs, sessions):
                    for candidate in (alias / directory.name, alias / ".." / directory.name,
                                      root / "missing" / ".." / directory.name,
                                      Path("/var") / ".." / directory.name):
                        args = [brain, logs, sessions]
                        args[args.index(directory)] = candidate
                        with self.subTest(directory=directory, candidate=candidate):
                            with self.assertRaises(ValueError):
                                token_gate([args[0]], [args[1]], args[2], now, utc)
                            result = subprocess.run([sys.executable, str(CLI), 'usage', '--ledger', str(root / 'ledger'),
                                '--now', NOW, '--agy-brain-dir', str(args[0]), '--agy-log-dir', str(args[1]),
                                '--codex-sessions-dir', str(args[2])], capture_output=True, text=True, env=isolated_env(root))
                            self.assertFalse(json.loads(result.stdout)['agy_allowed_next'])
                            self.assertEqual(json.loads(result.stdout)['token_gate_status'], 'unavailable')
            finally:
                alias.unlink()

    def test_malformed_429_and_single_warning(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ('brain', 'logs', 'sessions'): (root / name).mkdir()
            add_zero_agy_sample(root / 'brain')
            (root / 'sessions/one.jsonl').write_text(json.dumps({'timestamp': NOW, 'payload': {'type': 'token_count', 'info': {'total_token_usage': {'input_tokens': 10, 'output_tokens': 0}}}}), encoding="utf-8")
            log = root / 'logs/acp-server-20261126_090000-1.log'
            args = [sys.executable, str(CLI), 'usage', '--ledger', str(root / 'ledger'), '--now', NOW,
                    '--agy-brain-dir', str(root / 'brain'), '--agy-log-dir', str(root / 'logs'),
                    '--codex-sessions-dir', str(root / 'sessions')]
            for line, expected in (('broken HTTP 429', 0), ('I1332 99:99:99.000000 42 monitor.go:1] HTTP 429', 1)):
                log.write_text(line + '\n', encoding="utf-8")
                result = subprocess.run(args, capture_output=True, text=True, env=isolated_env(root))
                data = json.loads(result.stdout)
                self.assertEqual(data['agy_allowed_next'], not expected)
                self.assertEqual(data['rate_limit_429'], None if expected else 0)
                if expected:
                    self.assertEqual(data['token_gate_status'], 'unavailable')
                self.assertEqual(result.stderr.count('AGY safety monitor'), expected)
            log.write_text('I1126 09:59:00.000000 42 monitor.go:1] LLM Monitor sonar: Calling LLM (model: sonar)\n' * 5, encoding="utf-8")
            result = subprocess.run(args, capture_output=True, text=True, env=isolated_env(root))
            self.assertEqual(json.loads(result.stdout)['agy_safety_monitor']['stage3_calls'], 5)
            self.assertEqual(result.stderr.count('AGY safety monitor'), 1)

    def test_null_usage_across_window_and_last_dedup(self):
        from datetime import datetime, timezone
        from conflux_token_gate import session_tokens
        from conflux_usage import utc
        now = datetime(2026, 11, 26, 10, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'session.jsonl'
            def event(stamp, info):
                return dict(timestamp=stamp, payload=dict(type='token_count', info=info))
            total = dict(input_tokens=100, cached_input_tokens=60, output_tokens=10)
            delta = dict(input_tokens=20, cached_input_tokens=10, output_tokens=5)
            rows = [event('2026-11-26T04:59:00Z', {'total_token_usage': total}),
                    event('2026-11-26T05:00:00Z', None), event(NOW, {'last_token_usage': delta}),
                    event(NOW, {'last_token_usage': delta}), event(NOW, {'total_token_usage': None})]
            path.write_text('\n'.join(map(json.dumps, rows)), encoding="utf-8")
            self.assertEqual(session_tokens(path, now, utc), 15)
            path.write_text('\n'.join(map(json.dumps, rows[1:])), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, 'missing_baseline'):
                session_tokens(path, now, utc)
