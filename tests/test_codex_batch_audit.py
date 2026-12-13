"""批次调度错误和读查询一致性回归；使用临时 SQLite。"""
import unittest
from unittest.mock import patch
from core import codex_batch_service as batch, codex_retry_service as retry, db
from tests import test_codex_retry_performance as storage


class CodexBatchAuditTests(unittest.TestCase):
    def setUp(self):
        storage.CodexRetryPerformanceTests.setUp(self)
        batch.ensure_schema()
        self.stack.enter_context(patch.object(retry,'reload_settings'))
        self.stack.enter_context(patch.object(retry,'_LOG_DIR',self.root/'retry-logs'))

    def seed(self,status='running'):
        with batch.closing(batch._connect()) as conn,conn:
            run_id=conn.execute("INSERT INTO codex_batches(status,target,workers,free_no_trial,never_succeeded,created_at) VALUES(?,1,1,0,0,'now')",(status,)).lastrowid
        return batch.get_batch(run_id)

    def test_stop_while_every_candidate_busy_checks_before_next(self):
        run=self.seed()
        seen=[]
        def candidates(options):
            for i in range(1,6):
                seen.append(i)
                yield {'id':i,'email':f'user{i}@example.test'}
        def reserve(email):
            batch.stop(run['id'])
            return None
        lease=unittest.mock.Mock()
        with patch.object(batch,'_candidates',side_effect=candidates),patch.object(retry,'reserve',side_effect=reserve):
            batch._run(run,lease)
        self.assertEqual(seen,[1])
        self.assertEqual(batch.get_batch(run['id'])['status'],'stopped')
        lease.close.assert_called_once()

    def test_completion_write_failure_does_not_leave_running_details(self):
        run=self.seed()
        def worker(email,reservation=None,**kw):
            retry.release(email,reservation)
            return {'ok':True}
        with patch.object(retry,'run_worker',side_effect=worker),patch.object(batch,'_complete',side_effect=OSError('persist failed')):
            batch._run(run,unittest.mock.Mock())
        row=batch.get_batch(run['id'])
        self.assertEqual(row['status'],'failed')
        self.assertEqual(row['running_count'],0)
        self.assertTrue(all(not retry.is_retrying(r['email']) for r in row['attempts']))

    def test_orphan_is_recovered_by_history_without_server_restart(self):
        run=self.seed()
        with batch.closing(batch._connect()) as conn,conn:
            conn.execute("INSERT INTO codex_batch_attempts(batch_id,account_id,email,status,created_at) VALUES(?,1,'user1@example.test','running','now')",(run['id'],))
        result=batch.batch_history()
        self.assertIsNone(result['active_batch'])
        self.assertEqual(result['batches'][0]['status'],'interrupted')
        self.assertEqual(batch.get_batch(run['id'])['running_count'],0)

    def test_detail_queries_share_read_snapshot_during_delete(self):
        run=self.seed('completed')
        with batch.closing(batch._connect()) as conn,conn:
            conn.execute("INSERT INTO codex_batch_attempts(batch_id,account_id,email,status,created_at) VALUES(?,1,'user1@example.test','success','now')",(run['id'],))
        original=batch._connect;deleted=[]
        def connect():
            conn=original()
            def trace(sql):
                if sql.startswith('SELECT status,COUNT(*)') and not deleted:
                    deleted.append(True)
                    with batch.closing(original()) as writer,writer:
                        writer.execute('DELETE FROM codex_batch_attempts WHERE batch_id=?',(run['id'],))
                        writer.execute('DELETE FROM codex_batches WHERE id=?',(run['id'],))
            conn.set_trace_callback(trace)
            return conn
        with patch.object(batch,'_connect',side_effect=connect):
            result=batch.get_batch(run['id'])
        self.assertEqual((result['success_count'],len(result['attempts'])),(1,1))
        self.assertIsNone(batch.get_batch(run['id']))

    def test_polling_does_not_repeat_schema_ddl(self):
        run=self.seed('completed')
        queries=[];original=db._sqlite_conn
        def connect():
            conn=original();conn.set_trace_callback(queries.append);return conn
        with patch.object(db,'_sqlite_conn',side_effect=connect):
            for _ in range(3):batch.batch_history();batch.get_batch(run['id'])
        self.assertFalse([sql for sql in queries if sql.strip().startswith('CREATE ')])
