"""Offline selector tests: no real DB, Render, or credentials required."""
import ast
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

class Connection:
    def cursor(self): return self
    def execute(self, sql): assert sql == 'SELECT 1'
    def fetchone(self): return (1,)
    def rollback(self): pass
    def close(self): pass

class TargetSelectionTests(unittest.TestCase):
    def select(self, selected='TIDB2', hint='TIDB1', failover=False,
               blocked=(), failures=None, configured=('TIDB1','TIDB2')):
        self.attempts = []
        failures = failures or {}
        blocked = set(blocked)
        integrity = types.SimpleNamespace(
            target_blocked=lambda t: t in blocked,
            can_promote=lambda t, scope: False,
            quota_error=lambda e: 'ru quota' in str(e).lower(),
            target_failed=lambda t, e: blocked.add(t) if 'ru quota' in str(e).lower() else None,
        )
        def connect(t, pooled=True):
            self.attempts.append(t)
            if t in failures: raise failures[t]
            return Connection()
        def candidates(t, allow_failover):
            other = 'TIDB2' if t == 'TIDB1' else 'TIDB1'
            return [t] + ([other] if allow_failover and other in configured else [])
        env = dict(tidb_selected_target=lambda: selected,
                   tidb_preferred_target=lambda: 'TIDB1' if selected == 'AUTO' else selected,
                   tidb_failover_enabled=lambda: failover,
                   get_cloud_mirror_source_hint=lambda: hint,
                   tidb_target_candidates=candidates,
                   tidb_target_configured=lambda t: t in configured,
                   AdaptedConnection=lambda c: c,
                   _raw_mysql_connection_for_target=connect)
        root = Path(__file__).resolve().parents[1]
        source = ast.parse((root / 'database.py').read_text(encoding='utf-8'))
        node = next(n for n in source.body if isinstance(n, ast.FunctionDef) and n.name == '_select_mysql_connection')
        exec(compile(ast.Module(body=[node], type_ignores=[]), 'database.py', 'exec'), env)
        with patch.dict(sys.modules, {'tidb_integrity': integrity}):
            return env['_select_mysql_connection']()[1]

    def test_pinned_target_ignores_old_writer_hint(self):
        self.assertEqual(self.select(blocked=('TIDB1',)), 'TIDB2')
        self.assertEqual(self.attempts, ['TIDB2'])

    def test_pin_never_falls_back(self):
        with self.assertRaisesRegex(RuntimeError, r'TIDB2: quota_cooldown'):
            self.select(blocked=('TIDB2',))
        self.assertEqual(self.attempts, [])

    def test_failover_preserves_writer_hint(self):
        self.assertEqual(self.select(failover=True), 'TIDB1')
        self.assertEqual(self.attempts, ['TIDB1'])

    def test_auto_failover_after_quota_failure(self):
        self.assertEqual(self.select(selected='AUTO', failover=False,
                                     failures={'TIDB1': RuntimeError('RU quota exhausted')}), 'TIDB2')
        self.assertEqual(self.attempts, ['TIDB1','TIDB2'])

    def test_all_errors_and_no_secret(self):
        with self.assertRaises(RuntimeError) as ctx:
            self.select(failover=True, blocked=('TIDB1',),
                        failures={'TIDB2': RuntimeError('secret connection string')})
        message = str(ctx.exception)
        self.assertIn('TIDB1: quota_cooldown', message)
        self.assertIn('TIDB2: RuntimeError', message)
        self.assertNotIn('secret connection string', message)

    def test_missing_credentials(self):
        with self.assertRaisesRegex(RuntimeError, r'TIDB2: not_configured'):
            self.select(configured=('TIDB1',))
        self.assertEqual(self.attempts, [])

if __name__ == '__main__':
    unittest.main()
