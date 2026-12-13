"""Codex 历史批次分页与安全删除，仅操作临时 SQLite。"""
import unittest
import sqlite3
from unittest.mock import patch
from core import codex_batch_service as batch, db
from tests import test_codex_retry_performance as storage


class CodexBatchHistoryTests(unittest.TestCase):
    def setUp(self):
        storage.CodexRetryPerformanceTests.setUp(self)
        batch.ensure_schema()

    def seed(self,count=125):
        with batch.closing(batch._connect()) as conn,conn:
            conn.executemany("INSERT INTO codex_batches(id,status,target,workers,free_no_trial,never_succeeded,created_at) "
                             "VALUES(?,'completed',1,1,0,0,'2026-12-13T12:00:00')",[(i,) for i in range(1,count+1)])
            conn.execute("INSERT INTO codex_batch_attempts(batch_id,account_id,email,status,created_at) "
                         "VALUES(1,1,'user1@example.test','success','now')")

    def client(self):
        from webui.app import create_app
        client=create_app(auth_code='test-auth').test_client()
        client.environ_base.update(HTTP_X_AUTH_CODE='test-auth')
        return client

    def test_pages_beyond_fifty_and_global_active(self):
        self.seed()
        lease=batch.acquire_inspection_lease('codex-batch')
        self.assertIsNotNone(lease)
        self.addCleanup(lease.close)
        with batch.closing(batch._connect()) as conn,conn:
            conn.execute("UPDATE codex_batches SET status='running' WHERE id=125")
        one=batch.batch_history()
        two=batch.batch_history(page=2)
        three=batch.batch_history(page=99)
        self.assertEqual((one['total'],one['pages'],one['page']),(125,3,1))
        self.assertEqual([r['id'] for r in two['batches']],list(range(75,25,-1)))
        self.assertEqual(three['batches'][-1]['id'],1)
        self.assertEqual(three['page'],3)
        self.assertEqual(two['active_batch']['id'],125)
        self.assertEqual(len(batch.list_batches()),50)

    def test_delete_terminal_batch_leaves_accounts_credentials_and_other_batches(self):
        self.seed(2)
        db.update_account_codex_status('user1@example.test','success')
        db.upsert_codex_credential({'email':'user1@example.test','access_token':'fixture-only'},'codex-test.json')
        before=db.get_account(1)
        self.assertTrue(batch.delete_batch(1))
        self.assertIsNone(batch.get_batch(1))
        self.assertEqual(batch.email_list(1),'')
        self.assertIsNotNone(batch.get_batch(2))
        self.assertEqual(db.get_account(1),before)
        self.assertIn('fixture-only',db.read_codex_credential('codex-test.json')[0])
        self.assertFalse(batch.delete_batch(1))

    def test_active_and_stopping_rejected_without_removing_attempts(self):
        self.seed(1)
        for status in ['running','stopping']:
            with batch.closing(batch._connect()) as conn,conn:
                conn.execute('UPDATE codex_batches SET status=? WHERE id=1',(status,))
            with self.assertRaises(ValueError):batch.delete_batch(1)
            self.assertEqual(batch.get_batch(1)['attempted_count'],1)

    def test_delete_rolls_back_both_tables_on_write_failure(self):
        self.seed(1)
        with batch.closing(batch._connect()) as conn,conn:
            conn.execute("CREATE TRIGGER prevent_delete BEFORE DELETE ON codex_batches BEGIN SELECT RAISE(ABORT,'disk failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):batch.delete_batch(1)
        self.assertEqual(batch.get_batch(1)['attempted_count'],1)

    def test_empty_and_last_page_after_deletion(self):
        result=batch.batch_history(page=99)
        self.assertEqual((result['batches'],result['total'],result['page'],result['pages']),([],0,1,1))
        self.seed(51)
        self.assertTrue(batch.delete_batch(1))
        result=batch.batch_history(page=2)
        self.assertEqual((result['page'],result['pages'],result['total']),(1,1,50))

    def test_api_validation_auth_delete_and_conflict(self):
        self.seed(3)
        client=self.client()
        for query in ['page=0','page=bad','limit=0','limit=101','page=-1','limit=1.2']:
            self.assertEqual(client.get('/api/codex/batches?'+query).status_code,400)
        result=client.get('/api/codex/batches?page=2&limit=2')
        self.assertEqual(result.status_code,200)
        self.assertEqual([r['id'] for r in result.json['batches']],[1])
        with batch.closing(batch._connect()) as conn,conn:
            conn.execute("UPDATE codex_batches SET status='running' WHERE id=3")
        self.assertEqual(client.delete('/api/codex/batches/3').status_code,409)
        self.assertEqual(client.delete('/api/codex/batches/1').status_code,200)
        self.assertEqual(client.delete('/api/codex/batches/1').status_code,404)
        self.assertEqual(client.get('/api/codex/batches/1/emails').status_code,404)
        client.environ_base.pop('HTTP_X_AUTH_CODE')
        self.assertEqual(client.delete('/api/codex/batches/2').status_code,401)
        self.assertIsNotNone(batch.get_batch(2))

    def test_history_uses_sql_pagination(self):
        self.seed()
        queries=[];connect=batch._connect
        def traced():
            conn=connect();conn.set_trace_callback(queries.append);return conn
        with patch.object(batch,'_connect',side_effect=traced), \
             patch.object(db,'_load_accounts',side_effect=AssertionError('full read')):
            self.assertEqual(len(batch.batch_history(page=2)['batches']),50)
        self.assertTrue(any('LIMIT 50 OFFSET 50' in sql for sql in queries))
