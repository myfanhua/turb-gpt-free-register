"""批次候选在 SQLite 排除密码注册中账号，避免解码整批不可用凭据。"""
import json
import unittest
from unittest.mock import patch

from core import codex_batch_service as batch, db
from tests import test_codex_retry_performance as storage


class CodexBatchCandidateScanTests(unittest.TestCase):
    def setUp(self):
        storage.CodexRetryPerformanceTests.setUp(self)
        self.options = dict(free_no_trial=False, never_succeeded=False)

    def test_skipped_accounts_are_not_decoded_or_transferred(self):
        rows = [dict(id=i, email=f'u{i}@example.test',
                     extra_json={'registration_stage': 'password_registered'},
                     access_token='x' * 2048) for i in range(1, 1001)]
        rows.append(dict(id=1001, email='ready@example.test'))
        db._save_accounts(rows)
        statements = []
        connect = batch._connect

        def traced_connect():
            conn = connect()
            conn.set_trace_callback(statements.append)
            return conn

        with patch.object(batch, '_connect', side_effect=traced_connect), \
             patch.object(batch.json, 'loads', wraps=json.loads) as decode:
            accounts = list(batch._candidates(self.options))
        self.assertEqual([a['id'] for a in accounts], [1001])
        print(f'candidate-scan: skipped=1000 eligible=1 payload_decodes={decode.call_count}')
        self.assertEqual(decode.call_count, 1)
        selects = [s for s in statements if s.startswith('SELECT id,payload FROM accounts')]
        self.assertEqual(len(selects), 2)  # One matching page, then exhaustion.

    def test_sql_filter_preserves_python_semantics_for_legacy_extra_json(self):
        extras = [None, {}, '', 'bad json', [], 1, True,
                  {'registration_stage': 'password_registered'},
                  json.dumps({'registration_stage': 'password_registered'}),
                  {'registration_stage': None}, {'registration_stage': ['password_registered']},
                  {'registration_stage': 'PASSWORD_REGISTERED'},
                  '["password_registered"]', 'null', 'true', '1']
        rows = [dict(id=i, email=f'u{i}@example.test', extra_json=extra)
                for i, extra in enumerate(extras, 1)]
        db._save_accounts(rows)
        expected = [r['id'] for r in rows if not db._matches_codex_status_filter(r, 'password_registered')]
        self.assertEqual([r['id'] for r in batch._candidates(self.options)], expected)

    def test_claim_rechecks_stage_after_candidate_selection(self):
        db._save_accounts([dict(id=1, email='ready@example.test')])
        account = next(batch._candidates(self.options))
        with batch.closing(batch._connect()) as conn, conn:
            batch_id = conn.execute("INSERT INTO codex_batches(status,target,workers,free_no_trial,"
                                    "never_succeeded,created_at) VALUES('running',1,1,0,0,'now')").lastrowid
        options = dict(self.options, id=batch_id)
        with db._LOCK, db._account_for_update(1) as row:
            row['extra_json'] = {'registration_stage': 'password_registered'}
        self.assertFalse(batch._claim(options, account))
        self.assertEqual(batch.get_batch(batch_id)['attempted_count'], 0)
