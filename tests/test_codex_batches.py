"""目标批次回归：临时 SQLite，假补跑，不访问生产或 OAuth。"""
import threading
import time
import unittest
from unittest.mock import patch

from core import codex_batch_service as batch, codex_retry_service as retry, db
from tests import test_codex_retry_performance as storage


class CodexBatchTests(unittest.TestCase):
    # 使用现有安全数据库 fixture。
    def setUp(self):
        storage.CodexRetryPerformanceTests.setUp(self)
        self.stack.enter_context(patch.object(retry, '_LOG_DIR', self.root/'retry-logs'))
        self.stack.enter_context(patch.object(retry, 'reload_settings'))
        batch.ensure_schema()
        self.client = None

    def seed(self, rows):
        db._save_accounts([dict(id=i, email=f'u{i}@example.test', codex_status='failed', **extra)
                           for i, extra in enumerate(rows, 1)])

    def fake_worker(self, email, reservation=None, **kw):
        try:
            ok = not email.startswith('u1@')
            db.update_account_codex_status(email, 'success' if ok else 'failed')
            return {'ok': ok}
        finally:
            retry.release(email, reservation)

    def wait_batch(self, batch_id):
        deadline = time.monotonic()+8
        while time.monotonic()<deadline:
            row=batch.get_batch(batch_id)
            if row['status'] not in batch.ACTIVE:
                # 结束状态写入后仍需等 lease 释放。
                lease=batch.acquire_inspection_lease('codex-batch')
                if lease:
                    lease.close()
                    return row
            time.sleep(.01)
        self.fail('batch did not finish')

    def test_failures_replaced_and_target_not_overshot(self):
        self.seed([{} for _ in range(12)])
        with patch.object(retry, 'run_worker', side_effect=self.fake_worker) as worker:
            started=batch.start({'target':5,'workers':8})
            result=self.wait_batch(started['id'])
        self.assertEqual((result['status'], result['success_count'], result['attempted_count']), ('completed',5,6))
        self.assertEqual(worker.call_count,6)
        self.assertTrue(all(not c.kwargs['reload_config'] for c in worker.call_args_list))
        retry.reload_settings.assert_called_once()
        self.assertEqual(len(batch.email_list(started['id']).splitlines()),6)

    def test_eligibility_default_and_strict_unknown_excluded(self):
        self.seed([{'plan_type':'free','eligible_promo_campaigns':{}},
                   {'plan_type':'free'}, {'plan_type':'plus'},
                   {'plan_type':'free','eligible_promo_campaigns':{'plus':{}}},
                   {'archived':True}, {'live_check_status':'deactivated'},
                   {'extra_json':'{"registration_stage":"password_registered"}'}])
        self.assertEqual([a['id'] for a in batch._candidates({'free_no_trial':False,'never_succeeded':False})],[1,2,3,4])
        self.assertEqual([a['id'] for a in batch._candidates({'free_no_trial':True,'never_succeeded':False})],[1])

    def test_ever_success_survives_failure_and_credential_deletion(self):
        self.seed([{}, {}, {}, {}])
        db.update_account_codex_status('u1@example.test','success')
        db.update_account_codex_status('u1@example.test','failed')
        db.upsert_codex_credential({'email':'u2@example.test','access_token':'private'}, 'codex-u2.json')
        db.delete_codex_credential('codex-u2.json')
        # Legacy credential is also success evidence even without the new account marker.
        db.upsert_codex_credential({'email':'u3@example.test'}, 'codex-u3.json')
        with db._account_for_update(email='u3@example.test') as row:
            row.pop('codex_ever_succeeded',None)
        self.assertEqual([a['id'] for a in batch._candidates({'free_no_trial':False,'never_succeeded':True})],[4])
        self.assertTrue(db.get_account(1)['codex_ever_succeeded'])

    def test_insert_preserves_old_and_new_success_evidence(self):
        self.seed([{}])
        db.insert_account(email='u1@example.test',access_token='test',codex_status='success')
        db.insert_account(email='u1@example.test',access_token='test',codex_status='failed')
        self.assertTrue(db.get_account(1)['codex_ever_succeeded'])
        with db._LOCK, db._account_for_update(acc_id=1) as row:
            row.pop('codex_ever_succeeded')
            row['codex_status']='success'
        db.insert_account(email='u1@example.test',access_token='test',codex_status='failed')
        self.assertTrue(db.get_account(1)['codex_ever_succeeded'])

    def test_exhaustion_and_busy_skip(self):
        self.seed([{},{}])
        token=retry.reserve('u2@example.test')
        try:
            with patch.object(retry,'run_worker',side_effect=self.fake_worker):
                row=self.wait_batch(batch.start({'target':4})['id'])
            self.assertEqual((row['status'],row['attempted_count']),('exhausted',1))
            self.assertEqual(row['success_count'],0)
        finally:
            retry.release('u2@example.test',token)

    def test_stop_and_single_active_batch(self):
        self.seed([{} for _ in range(8)])
        entered=threading.Event()
        def worker(email,reservation=None,**kw):
            with retry._RETRYING_LOCK:
                retry._RUNNING_THREADS[email] = threading.get_ident()
            entered.set()
            try:
                while not retry.is_stop_requested(email):
                    time.sleep(.005)
                return {'ok':False,'status':'stopped'}
            finally:
                retry.release(email,reservation)
        # 无注入异常；让假 worker 在停止标记出现后自行退出。
        with patch.object(retry,'run_worker',side_effect=worker), patch.object(retry,'_async_raise',return_value=False):
            run=batch.start({'target':5,'workers':1})
            self.assertTrue(entered.wait(2))
            with self.assertRaises(RuntimeError):batch.start({'target':1})
            batch.recover_interrupted()  # 活批次不可被另一个 app 初始化恢复掉。
            self.assertEqual(batch.get_batch(run['id'])['status'],'running')
            batch.stop(run['id'])
            result=self.wait_batch(run['id'])
        self.assertEqual(result['status'],'stopped')
        self.assertEqual(result['attempted_count'],1)
        self.assertIn('u1@example.test',batch.email_list(run['id']))

    def test_stale_stop_does_not_cancel_new_reservation(self):
        old=retry.reserve('user1@example.test');retry.release('user1@example.test',old)
        new=retry.reserve('user1@example.test')
        self.assertFalse(retry.request_stop('user1@example.test',reservation=old)['ok'])
        self.assertTrue(retry.is_retrying('user1@example.test'))
        self.assertFalse(retry.is_stop_requested('user1@example.test'))
        retry.release('user1@example.test',new)

    def test_duplicate_email_once_per_batch_and_pagination(self):
        self.seed([{} for _ in range(5)])
        with db._account_for_update(acc_id=2) as row:row['email']='U1@example.test'
        with patch.object(retry,'run_worker',side_effect=self.fake_worker):
            row=self.wait_batch(batch.start({'target':8})['id'])
        self.assertEqual(row['attempted_count'],4)
        first=batch.get_batch(row['id'],limit=2)['attempts']
        second=batch.get_batch(row['id'],after=first[-1]['id'],limit=2)['attempts']
        self.assertEqual(len(first+second),4)
        self.assertEqual(len({r['id'] for r in first+second}),4)

    def test_dispatch_start_failure_and_recovery_preserve_emails(self):
        self.seed([{}])
        with patch.object(batch.threading.Thread,'start',side_effect=RuntimeError('capacity')):
            with self.assertRaises(RuntimeError):batch.start({'target':1})
        self.assertEqual(batch.list_batches()[0]['status'],'failed')
        with batch.closing(batch._connect()) as conn,conn:
            run_id=conn.execute("INSERT INTO codex_batches(status,target,workers,free_no_trial,never_succeeded,created_at) VALUES('running',1,1,0,0,'now')").lastrowid
            conn.execute("INSERT INTO codex_batch_attempts(batch_id,account_id,email,status,created_at) VALUES(?,1,'u1@example.test','running','now')",(run_id,))
        run={'id':run_id}
        batch._recover()
        row=batch.get_batch(run['id'])
        self.assertEqual((row['status'],row['attempts'][0]['status']),('interrupted','interrupted'))
        self.assertEqual(batch.email_list(run['id']),'u1@example.test')

    def test_validation_and_api(self):
        for invalid in [[],None,{'target':True},{'target':0},{'target':1.2},{'workers':17},{'never_succeeded':'false'}]:
            with self.assertRaises(ValueError):batch.start(invalid)
        from webui.app import create_app
        client=create_app(auth_code='test-auth').test_client()
        client.environ_base.update(HTTP_X_AUTH_CODE='test-auth')
        self.assertEqual(client.get('/codex-batches').status_code,200)
        self.assertEqual(client.post('/api/codex/batches',json={'target':0}).status_code,400)
        self.assertEqual(client.get('/api/codex/batches/999').status_code,404)
        with patch.object(retry,'run_worker',side_effect=self.fake_worker):
            response=client.post('/api/codex/batches',json={'target':2,'workers':2})
            self.assertEqual(response.status_code,202)
            run=self.wait_batch(response.json['id'])
        data=client.get(f"/api/codex/batches/{run['id']}").json
        self.assertEqual(data['success_count'],2)
        self.assertNotIn('access_token',str(data));self.assertNotIn('secret',str(data))
        self.assertEqual(client.get(f"/api/codex/batches/{run['id']}/emails").status_code,200)
        self.assertEqual(client.get(f"/api/codex/batches/{run['id']}?after=bad").status_code,400)

    def test_real_worker_with_fake_oauth_and_stale_retrying(self):
        self.seed([{}])
        db.update_account_codex_status('u1@example.test','retrying')
        with patch('core.codex_oauth.run_codex_oauth',return_value={'ok':True,'status':'success'}):
            row=self.wait_batch(batch.start({'target':1})['id'])
        self.assertEqual(row['status'],'completed')
        self.assertTrue(db.get_account(1)['codex_ever_succeeded'])
        self.assertFalse(retry.is_retrying('u1@example.test'))

    def test_submit_failure_cleans_claim_and_reservation(self):
        self.seed([{}])
        with patch.object(batch.ThreadPoolExecutor,'submit',side_effect=RuntimeError('capacity')):
            row=self.wait_batch(batch.start({'target':1})['id'])
        self.assertEqual((row['status'],row['attempts'][0]['status']),('failed','failed'))
        self.assertFalse(retry.is_retrying('u1@example.test'))
        self.assertEqual(db.get_account(1)['codex_status'],'failed')

    def test_fresh_eligibility_checked_before_claim(self):
        self.seed([{'plan_type':'free','eligible_promo_campaigns':{}}])
        with batch.closing(batch._connect()) as conn,conn:
            run_id=conn.execute("INSERT INTO codex_batches(status,target,workers,free_no_trial,never_succeeded,created_at) VALUES('running',1,1,1,0,'now')").lastrowid
        run=batch.get_batch(run_id)
        account=next(iter(batch._candidates(run)))
        with db._LOCK, db._account_for_update(acc_id=1) as row:row['archived']=True
        self.assertFalse(batch._claim(run,account))
        self.assertEqual(batch.get_batch(run_id)['attempted_count'],0)

    def test_hot_path_never_loads_full_collection(self):
        self.seed([{} for _ in range(200)])
        with patch.object(db,'_load_accounts',side_effect=AssertionError('full read')), \
             patch.object(db,'_save_accounts',side_effect=AssertionError('full rewrite')), \
             patch.object(retry,'run_worker',side_effect=self.fake_worker):
            run=self.wait_batch(batch.start({'target':20,'workers':8})['id'])
        self.assertEqual(run['success_count'],20)
