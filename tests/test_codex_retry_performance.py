"""Codex 补跑状态写回与批量提交回归；仅使用临时 SQLite 和假调度器。"""
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from core import codex_retry_service, db
from webui.app import create_app


class CodexRetryPerformanceTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.multiple(codex_retry_service, _RETRYING=set(), _RESERVATIONS={},
                                               _RUNNING_THREADS={}, _RESERVED_AT={}, _STOP_REQUESTED=set()))
        missing = self.root / 'missing.json'
        self.stack.enter_context(patch.multiple(
            db, _ACCOUNTS_JSON=self.root/'accounts.json', _JOBS_JSON=self.root/'jobs.json',
            _OUTLOOK_JSON=missing, _GENERIC_API_EMAIL_JSON=missing, _DOMAIN_EMAIL_JSON=missing,
            _LEGACY_ACCOUNTS_JSON=missing, _LEGACY_JOBS_JSON=missing, _LEGACY_OUTLOOK_JSON=missing,
            _LEGACY_SQLITE=self.root/'missing.db', _CODEX_DIR=self.root/'codex', _CODEX_AGENT_DIR=self.root/'agent',
            _LEGACY_CODEX_EXPORT_STATE=missing, _LOG_DIR=self.root/'logs',
            _SQLITE_READY=False, _SQLITE_READY_PATH=None))
        db._save_accounts([dict(id=i, email=f'user{i}@example.test', codex_status='failed', created_at='2026-01-01',
                                access_token='token', totp_secret='secret', note='keep')
                           for i in range(1, 101)])

    def test_status_update_does_not_load_or_rewrite_collection(self):
        untouched = db.get_account(100)
        with patch.object(db, '_load_accounts', side_effect=AssertionError('full table read')), \
             patch.object(db, '_save_accounts', side_effect=AssertionError('full table rewrite')):
            self.assertTrue(db.update_account_codex_status('USER1@EXAMPLE.TEST', 'retrying'))
            self.assertTrue(db.update_account_codex_status('user1@example.test', 'failed', 'network'))
            self.assertFalse(db.update_account_codex_status('missing@example.test', 'success'))
        row = db.get_account(1)
        self.assertEqual((row['codex_status'], row['codex_error']), ('failed', 'network'))
        self.assertEqual((row['access_token'], row['totp_secret'], row['note']), ('token', 'secret', 'keep'))
        self.assertEqual(db.get_account(100), untouched)

    def test_deactivation_and_error_reset_keep_existing_semantics(self):
        self.assertTrue(db.update_account_codex_status('user1@example.test', 'deactivated', 'disabled'))
        row = db.get_account(1)
        self.assertEqual(row['live_check_status'], 'deactivated')
        self.assertFalse(row['live_check_ok'])
        self.assertEqual(row['live_check_error'], 'disabled')
        self.assertTrue(row['live_checked_at'])
        db.update_account_codex_status('user1@example.test', 'retrying')
        self.assertIsNone(db.get_account(1)['codex_error'])

    def test_unicode_case_and_empty_email_preserve_first_match_behavior(self):
        db._save_accounts([{'id': 1, 'email': 'ÜSER@example.test'},
                           {'id': 2, 'email': ''}, {'id': 3, 'email': ''}])
        self.assertTrue(db.update_account_codex_status('üser@example.test', 'success'))
        self.assertTrue(db.update_account_codex_status('', 'failed'))
        self.assertEqual(db.get_account(1)['codex_status'], 'success')
        self.assertEqual(db.get_account(2)['codex_status'], 'failed')
        self.assertNotIn('codex_status', db.get_account(3))

    def test_sql_only_updates_target_rows(self):
        statements = []
        original = db._sqlite_conn
        def connect():
            conn = original()
            conn.set_trace_callback(statements.append)
            return conn
        with patch.object(db, '_sqlite_conn', side_effect=connect):
            for i in range(1, 51):
                db.update_account_codex_status(f'user{i}@example.test', 'retrying')
        self.assertEqual(sum(sql.startswith('UPDATE accounts ') for sql in statements), 50)
        self.assertFalse(any(sql.startswith(('DELETE FROM accounts', 'INSERT INTO accounts')) for sql in statements))
        selects = [sql for sql in statements if sql.startswith('SELECT payload FROM accounts')]
        self.assertEqual(len(selects), 50)
        self.assertTrue(all(' WHERE ' in sql for sql in selects))

    def test_concurrent_completion_does_not_lose_other_accounts(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda i: db.update_account_codex_status(f'user{i}@example.test', 'success'),
                                    range(1, 51)))
        self.assertTrue(all(results))
        self.assertTrue(all(db.get_account(i)['codex_status'] == 'success' for i in range(1, 51)))
        self.assertEqual(db.get_account(100)['codex_status'], 'failed')

    def test_failed_write_rolls_back(self):
        before = db.get_account(1)
        with patch.object(db, '_account_line', side_effect=RuntimeError('failed write')):
            with self.assertRaises(RuntimeError):
                db.update_account_codex_status('user1@example.test', 'success')
        self.assertEqual(db.get_account(1), before)

    def test_batch_submission_uses_row_updates_and_preserves_validation(self):
        client = create_app(auth_code='test-auth').test_client()
        client.environ_base.update(HTTP_X_AUTH_CODE='test-auth', HTTP_ACCEPT_ENCODING='identity')
        db.checkpoint_registration_account(email='user2@example.test', access_token='token',
                                           extra={'registration_stage': 'password_registered', 'registration_password': 'pw'})
        db.update_account_codex_status('user3@example.test', 'deactivated')
        codex_retry_service.reserve('user4@example.test')
        with patch.object(db, '_load_accounts', side_effect=AssertionError('full table read')), \
             patch.object(db, '_save_accounts', side_effect=AssertionError('full table rewrite')), \
             patch.object(codex_retry_service, '_LOG_DIR', self.root/'retry-logs'), \
             patch('webui.app.threading.Thread') as dispatch:
            response = client.post('/api/codex/retry-bulk', json={
                'account_ids': [1, 1, 2, 3, 4, 'invalid', 999] + list(range(5, 55)), 'workers': 4})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data['started_count'], 51)
        self.assertEqual(len(data['skipped']), 5)
        self.assertEqual(db.get_account(1)['codex_status'], 'retrying')
        dispatch.return_value.start.assert_called_once()


if __name__ == '__main__':
    unittest.main()
