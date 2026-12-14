"""批次下载一致性及稀疏失败筛选性能；临时 SQLite，不调用实际授权。"""
import unittest
from unittest.mock import patch
from core import codex_batch_service as batch,db
from tests import test_codex_retry_performance as storage
from webui.app import create_app


class BatchDownloadAuditTests(unittest.TestCase):
    def setUp(self):
        storage.CodexRetryPerformanceTests.setUp(self)
        self.client=create_app(auth_code='audit').test_client()
        self.client.environ_base.update(HTTP_X_AUTH_CODE='audit',HTTP_ACCEPT_ENCODING='identity')
        with batch.closing(batch._connect()) as conn,conn:
            self.bid=conn.execute("INSERT INTO codex_batches(status,target,workers,free_no_trial,never_succeeded,created_at) VALUES('completed',1,1,0,0,'now')").lastrowid
            conn.executemany("INSERT INTO codex_batch_attempts(batch_id,account_id,email,status,reason,created_at) VALUES(?,?,?,'failed',?,'now')",
                             [(self.bid,i,f'u{i}@example.test','why '+str(i)) for i in range(1,4)])

    def test_concurrent_delete_cannot_turn_a_valid_download_into_empty_200(self):
        original=batch._connect;deleted=[]
        def connect():
            conn=original()
            def trace(sql):
                if sql.startswith('SELECT email FROM codex_batch_attempts') and not deleted:
                    deleted.append(True)
                    with batch.closing(original()) as writer,writer:
                        writer.execute('DELETE FROM codex_batch_attempts WHERE batch_id=?',(self.bid,))
                        writer.execute('DELETE FROM codex_batches WHERE id=?',(self.bid,))
            conn.set_trace_callback(trace);return conn
        with patch.object(batch,'_connect',side_effect=connect):
            result=self.client.get(f'/api/codex/batches/{self.bid}/emails?status=failed')
        self.assertEqual(result.status_code,200)
        self.assertEqual(result.text.splitlines(),['u1@example.test','u2@example.test','u3@example.test'])
        self.assertEqual(self.client.get(f'/api/codex/batches/{self.bid}/emails').status_code,404)

    def test_download_does_not_aggregate_counts_or_read_failure_payloads(self):
        original=batch._connect;statements=[]
        def connect():
            conn=original();conn.set_trace_callback(statements.append);return conn
        with patch.object(batch,'_connect',side_effect=connect):
            result=self.client.get(f'/api/codex/batches/{self.bid}/emails?status=failed')
        self.assertEqual(len(result.text.splitlines()),3)
        self.assertFalse(any('COUNT(' in s.upper() for s in statements),statements)
        self.assertFalse(any('SELECT id,account_id,email,status,reason' in s for s in statements),statements)

    def test_sparse_failure_filter_uses_partial_index(self):
        with batch.closing(batch._connect()) as conn,conn:
            conn.execute('DELETE FROM codex_batch_attempts')
            conn.executemany("INSERT INTO codex_batch_attempts(batch_id,account_id,email,status,reason,created_at) VALUES(?,?,?,?,?,'now')",
                             [(self.bid,i,f'u{i}@example.test','failed' if i%1000==0 else 'success','x'*1000) for i in range(1,10001)])
            sql="SELECT id,email,reason FROM codex_batch_attempts WHERE batch_id=? AND id>? AND status NOT IN ('success','running') ORDER BY id LIMIT 101"
            plan='; '.join(r['detail'] for r in conn.execute('EXPLAIN QUERY PLAN '+sql,(self.bid,0)))
            steps=[0]
            def progress():steps[0]+=1;return 0
            conn.set_progress_handler(progress,1);rows=conn.execute(sql,(self.bid,0)).fetchall();conn.set_progress_handler(None,0)
        print(f'failure filter plan={plan} vm_steps={steps[0]} matches={len(rows)}')
        self.assertEqual(len(rows),10)
        self.assertIn('idx_codex_batch_attempts_failed',plan)
        self.assertLess(steps[0],500)

    def test_missing_and_empty_downloads_remain_distinct_and_legacy_list_contract_kept(self):
        self.assertEqual(self.client.get(f'/api/codex/batches/{self.bid}/emails?status=success').status_code,200)
        self.assertEqual(self.client.get(f'/api/codex/batches/{self.bid}/emails?status=success').text,'')
        self.assertEqual(self.client.get('/api/codex/batches/999999/emails').status_code,404)
        self.assertEqual(batch.email_list(999999),'')

    def test_existing_database_index_upgrade_is_idempotent_and_tracks_status_changes(self):
        with batch.closing(batch._connect()) as conn,conn:
            conn.execute('DROP INDEX IF EXISTS idx_codex_batch_attempts_failed')
        for _ in range(2):
            with patch.object(db,'_SQLITE_READY',False),patch.object(db,'_SQLITE_READY_PATH',None):db._ensure_sqlite()
        with batch.closing(batch._connect()) as conn,conn:
            conn.execute("UPDATE codex_batch_attempts SET status='success' WHERE batch_id=? AND email='u1@example.test'",(self.bid,))
            plan='; '.join(r['detail'] for r in conn.execute("EXPLAIN QUERY PLAN SELECT id FROM codex_batch_attempts WHERE batch_id=? AND status NOT IN ('success','running') ORDER BY id",(self.bid,)))
        self.assertIn('idx_codex_batch_attempts_failed',plan)
        self.assertEqual(batch.email_list(self.bid,status_filter='failed').splitlines(),['u2@example.test','u3@example.test'])
