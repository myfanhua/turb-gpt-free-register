"""批次停止和提交失败的二次写回边界；临时库和假线程池。"""
import unittest
from unittest.mock import MagicMock,patch
from core import codex_batch_service as batch,codex_retry_service as retry,db
from tests import test_codex_retry_performance as storage
from webui.app import create_app


class BatchStopSubmitAuditTests(unittest.TestCase):
    def setUp(self):
        storage.CodexRetryPerformanceTests.setUp(self)
        self.stack.enter_context(patch.object(retry,'reload_settings'))
        self.client=create_app(auth_code='audit').test_client()
        self.client.environ_base.update(HTTP_X_AUTH_CODE='audit',HTTP_ACCEPT_ENCODING='identity')

    def seed(self,status='completed'):
        with batch.closing(batch._connect()) as conn,conn:
            bid=conn.execute("INSERT INTO codex_batches(status,target,workers,free_no_trial,never_succeeded,created_at) VALUES(?,1,1,0,0,'now')",(status,)).lastrowid
        return bid

    def test_stop_never_aggregates_counts_or_reads_reason_page(self):
        bid=self.seed('running');queries=[];connect=batch._connect
        def traced():
            conn=connect();conn.set_trace_callback(queries.append);return conn
        with patch.object(batch,'_connect',side_effect=traced):
            result=self.client.post(f'/api/codex/batches/{bid}/stop')
        self.assertEqual(result.status_code,200)
        self.assertEqual(batch._status(bid),'stopping')
        self.assertFalse(any('COUNT(' in sql.upper() for sql in queries),queries)
        self.assertFalse(any('SELECT id,account_id,email,status,reason' in sql for sql in queries),queries)

    def test_deleted_between_request_and_stop_returns_404_not_already_finished(self):
        bid=self.seed();original=batch.stop
        def racing_stop(*args,**kwargs):
            self.assertTrue(batch.delete_batch(bid))
            return original(*args,**kwargs)
        with patch.object(batch,'stop',side_effect=racing_stop):
            result=self.client.post(f'/api/codex/batches/{bid}/stop')
        self.assertEqual(result.status_code,404)
        self.assertEqual(self.client.post(f'/api/codex/batches/{bid}/stop').status_code,404)
        self.assertFalse(batch.stop(bid))

    def test_repeated_stop_and_finished_batch_keep_existing_semantics(self):
        bid=self.seed('running')
        for _ in range(2):
            result=self.client.post(f'/api/codex/batches/{bid}/stop')
            self.assertEqual(result.status_code,200)
            self.assertIn('已请求停止',result.json['message'])
        done=self.seed()
        result=self.client.post(f'/api/codex/batches/{done}/stop')
        self.assertEqual(result.status_code,200)
        self.assertIn('已结束',result.json['message'])

    def test_original_submission_reason_survives_secondary_account_write_failure(self):
        bid=self.seed('running');run=batch.get_batch(bid);original=db.update_account_codex_status
        def update(email,status,error=None):
            if status=='failed':raise OSError('account-status persistence unavailable')
            return original(email,status,error)
        executor=MagicMock();executor.__enter__.return_value=executor
        executor.submit.side_effect=RuntimeError('executor queue closed')
        with patch.object(batch,'ThreadPoolExecutor',return_value=executor),patch.object(db,'update_account_codex_status',side_effect=update):
            batch._run(run,MagicMock())
        result=batch.get_batch(bid);row=result['attempts'][0]
        self.assertEqual(row['status'],'failed')
        self.assertIn('executor queue closed',row['reason'])
        self.assertNotIn('account-status persistence unavailable',row['reason'])
        self.assertFalse(retry.is_retrying(row['email']))
        self.assertEqual(result['running_count'],0)

    def test_error_cleanup_must_not_release_a_new_reservation(self):
        bid=self.seed('running');run=batch.get_batch(bid);replacement=[]
        def failed_cleanup(email,token,error):
            retry.release(email,token);replacement.append((email,retry.reserve(email)))
            raise OSError('injected status writer failure')
        executor=MagicMock();executor.__enter__.return_value=executor
        executor.submit.side_effect=RuntimeError('executor queue closed')
        with patch.object(batch,'ThreadPoolExecutor',return_value=executor),patch.object(retry,'fail_submission',side_effect=failed_cleanup):
            batch._run(run,MagicMock())
        email,token=replacement[0]
        self.assertEqual(retry._RESERVATIONS[email],token)
        self.assertIn('executor queue closed',batch.get_batch(bid)['attempts'][0]['reason'])
        retry.release(email,token)
