"""Isolated environment for subprocess tests that exercise local user paths."""
import os


def isolated_env(home):
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith('CONFLUX_')
           and key.upper() not in {'PYTHONPATH', 'PYTHONHOME', 'PYTHONUSERBASE', 'PYTHONSTARTUP'}}
    env.update(HOME=str(home), USERPROFILE=str(home), TZ='UTC', PYTHONNOUSERSITE='1')
    return env


def load_tests(loader, tests, pattern):
    import unittest
    from unittest.mock import patch

    class EnvironmentTests(unittest.TestCase):
        def test_removes_inherited_conflux_overrides(self):
            with patch.dict(os.environ, {'CONFLUX_AGY_BRAIN_DIR': '/outside/brain',
                                         'CONFLUX_CODEX_DIR': '/outside/sessions',
                                         'CONFLUX_LEDGER': '/outside/ledger'}):
                env = isolated_env('/tmp/sandbox-home')
            self.assertFalse(any(key.upper().startswith('CONFLUX_') for key in env))
            self.assertEqual((env['HOME'], env['USERPROFILE'], env['TZ']),
                             ('/tmp/sandbox-home', '/tmp/sandbox-home', 'UTC'))

    return loader.loadTestsFromTestCase(EnvironmentTests)
