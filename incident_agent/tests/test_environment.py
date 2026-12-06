"""Offline tests for reset, restore and the repair tool against a fake PostgreSQL."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from incident_agent import db, environment, remediation
from incident_agent.config import SafeError, Target


class FakePostgres:
    def __init__(self):
        self.override = None
        self.pool_read_only = False
        self.sessions = 10
        self.statements = []

    def sql(self, target, statement, as_app=False):
        self.statements.append(statement)
        if 'pg_db_role_setting' in statement:
            return json.dumps([[f'default_transaction_read_only={self.override}']] if self.override else [])
        if statement.startswith('SHOW transaction_read_only'):
            return 'on\n' if self.override == 'on' else 'off\n'
        if 'SET default_transaction_read_only = on' in statement:
            self.override = 'on'
            return ''
        if 'RESET default_transaction_read_only' in statement:
            self.override = None
            return ''
        if 'pg_terminate_backend' in statement:
            terminated, self.sessions = self.sessions, 10
            self.pool_read_only = self.override == 'on'
            return f'{terminated}\n'
        raise AssertionError('unexpected statement')


class EnvironmentTest(unittest.TestCase):
    def setUp(self):
        self.pg = FakePostgres()
        self.target = Target(context='ctx', namespace='ns', cluster_label='lbl')
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        for patcher in (mock.patch.object(db, 'sql', self.pg.sql),
                        mock.patch.object(environment, 'STATE_DIR', Path(state.name)),
                        mock.patch.object(environment.time, 'sleep')):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_reset_leaves_pool_read_only(self):
        result = environment.reset(self.target)
        self.assertEqual(result['state'], 'incident')
        self.assertEqual(self.pg.override, 'on')
        self.assertTrue(self.pg.pool_read_only)
        self.assertIn('fault_applied_at', result)

    def test_reset_is_repeatable(self):
        environment.reset(self.target)
        environment.reset(self.target)
        self.assertTrue(self.pg.pool_read_only)

    def test_restore_returns_to_healthy(self):
        environment.reset(self.target)
        result = environment.restore(self.target)
        self.assertEqual(result['state'], 'healthy')
        self.assertIsNone(self.pg.override)
        self.assertFalse(self.pg.pool_read_only)

    def test_lock_rejects_concurrent_run(self):
        with environment._lock(self.target):
            with self.assertRaises(SafeError):
                environment.reset(self.target)

    def test_config_only_repair_keeps_old_sessions(self):
        environment.reset(self.target)
        result = remediation.restore_orders_writes(self.target, refresh_existing_sessions=False)
        self.assertEqual(result['fresh_session_read_only'], 'off')
        self.assertEqual(result['sessions_terminated'], 0)
        self.assertTrue(self.pg.pool_read_only)
        self.assertNotIn('resolved', json.dumps(result))

    def test_full_repair_refreshes_sessions(self):
        environment.reset(self.target)
        result = remediation.restore_orders_writes(self.target, refresh_existing_sessions=True)
        self.assertEqual(result['sessions_terminated'], 10)
        self.assertFalse(self.pg.pool_read_only)

    def test_repair_requires_boolean(self):
        with self.assertRaises(TypeError):
            remediation.restore_orders_writes(self.target, refresh_existing_sessions='yes')


class SafeErrorTest(unittest.TestCase):
    def test_failed_command_hides_output(self):
        from incident_agent import config
        failed = mock.Mock(returncode=1, stdout='', stderr='password=hunter2')
        with mock.patch.object(config.subprocess, 'run', return_value=failed):
            with self.assertRaises(SafeError) as ctx:
                config.run(['kubectl', 'exec', 'x'])
        self.assertNotIn('hunter2', str(ctx.exception))


if __name__ == '__main__':
    unittest.main()
