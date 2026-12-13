"""全仓审计新增回归：隔离 SQLite，无真实授权、邮箱换绑或网络请求。"""
import sqlite3
import threading
import unittest
from concurrent.futures import Future
from unittest.mock import Mock, patch
from core import db, codex_agent_service as agent, extract_link_service as extract, twofa_service as twofa, email_change_service as change
from tests import test_codex_retry_performance as storage
from webui.app import create_app


class FullAuditTests(unittest.TestCase):
    def setUp(self):
        storage.CodexRetryPerformanceTests.setUp(self)
        self.registration_submit = self.stack.enter_context(patch("webui.app.svc.submit_registration", return_value=[]))
        self.stack.enter_context(patch("webui.app.config_editor.update_config", side_effect=AssertionError("unexpected config write")))

    def client(self, code='test-auth'):
        client=create_app(auth_code=code).test_client()
        client.environ_base['HTTP_X_AUTH_CODE']=code
        return client

    def test_auth_non_ascii_invalid_and_valid_codes_never_500(self):
        client=self.client()
        self.assertEqual(client.get('/api/summary',headers={'X-Auth-Code':'错误授权码'}).status_code,401)
        self.assertEqual(self.client('中文授权码').get('/api/summary').status_code,200)

    def test_auth_app_instances_do_not_share_codes(self):
        first=self.client('one');second=self.client('two')
        self.assertEqual(first.get('/api/summary').status_code,200)
        self.assertEqual(first.get('/api/summary',headers={'X-Auth-Code':'two'}).status_code,401)
        self.assertEqual(second.get('/api/summary').status_code,200)

    def test_login_rejects_backslash_external_redirect(self):
        response=self.client().post('/login',data={'auth_code':'test-auth','next':'/\\evil.example'})
        self.assertEqual(response.status_code,302)
        self.assertEqual(response.headers['Location'],'/')

    def test_api_rejects_non_object_json_and_malformed_before_side_effects(self):
        client=self.client()
        for path in ['/api/config','/api/codex/retry','/api/jobs','/api/accounts/archive-bulk']:
            for value in [[1], 'x', 7, True, None]:
                with self.subTest(path=path,value=value):
                    response=client.post(path,data=__import__('json').dumps(value),content_type='application/json')
                    self.assertEqual(response.status_code,400)
                    self.assertIn('error',response.json)
        self.assertEqual(client.post('/api/jobs',data='{',content_type='application/json').status_code,400)

    def test_unary_account_updates_never_read_or_rewrite_whole_table(self):
        before=db.get_account(100)
        with patch.object(db,'_load_accounts',side_effect=AssertionError('full table read')),patch.object(db,'_save_accounts',side_effect=AssertionError('full table rewrite')):
            self.assertTrue(db.update_account_note(1,'test'))
            self.assertTrue(db.archive_account(1,True))
            for claim,mark,finish in [(db.claim_account_extract,db.mark_account_extract_running,db.update_account_extract),
                                      (db.claim_account_codex_agent,db.mark_account_codex_agent_running,db.update_account_codex_agent),
                                      (db.claim_account_totp_setup,db.mark_account_totp_setup_running,db.update_account_totp_secret)]:
                self.assertTrue(claim(1));self.assertTrue(mark(1));self.assertTrue(finish(1,{'status':'failed','error':'test'}))
            self.assertTrue(db.claim_account_email_change(1,'outlook'))
            self.assertTrue(db.mark_account_email_change_running(1,'new@example.test'))
            self.assertTrue(db.finish_account_email_change(1,ok=False,error='test'))
            updated,missing=db.update_accounts_note([1,2,999],'bulk')
            self.assertEqual(len(updated),2);self.assertEqual(len(missing),1)
            self.assertEqual(len(db.archive_accounts([1,2],False)[0]),2)
            self.assertTrue(db.delete_account(2))
            self.assertEqual(len(db.delete_accounts([3,4])[0]),2)
        self.assertEqual(db.get_account(100),before)

    def test_agent_credential_and_account_save_are_atomic(self):
        before=db.get_account(1)
        with patch.object(db,'_account_line',side_effect=RuntimeError('serialization failure')):
            with self.assertRaises(RuntimeError):
                db.update_account_codex_agent(1,{'ok':True,'auth_json':{'access_token':'fixture-token'}})
        self.assertEqual(db.get_account(1),before)
        self.assertIsNone(db.get_codex_agent_credential(1))

    def test_cancelled_extract_and_agent_return_slots_and_fail_claim(self):
        for module,enqueue,field,extra in [(agent,agent.enqueue_account_codex_agent,'codex_agent_status',{}),
                                           (extract,extract.enqueue_account_extract,'extract_link_status',{'cdk':'fixture'})]:
            with self.subTest(module=module.__name__):
                future=Future();slots=threading.BoundedSemaphore(1)
                with patch.object(module,'_QUEUE_SLOTS',slots),patch.object(module._EXECUTOR,'submit',return_value=future):
                    queued=enqueue(account_id=1,email='user1@example.test',access_token='fixture',**extra)
                    self.assertTrue(queued['accepted']);self.assertTrue(future.cancel())
                    self.assertTrue(slots.acquire(blocking=False));slots.release()
                self.assertEqual(db.get_account(1)[field],'failed')

    def test_submit_failures_release_slots_and_clear_claims(self):
        for module,enqueue,field,extra in [(agent,agent.enqueue_account_codex_agent,'codex_agent_status',{}),
                                           (extract,extract.enqueue_account_extract,'extract_link_status',{'cdk':'fixture'})]:
            with self.subTest(module=module.__name__):
                slots=threading.BoundedSemaphore(1)
                with patch.object(module,'_QUEUE_SLOTS',slots),patch.object(module._EXECUTOR,'submit',side_effect=RuntimeError('capacity')):
                    with self.assertRaises(RuntimeError):enqueue(account_id=1,email='user1@example.test',access_token='fixture',**extra)
                    self.assertTrue(slots.acquire(blocking=False));slots.release()
                self.assertEqual(db.get_account(1)[field],'failed')

    def test_email_change_claim_exception_and_log_error_do_not_leak_slot(self):
        for kind in ['claim','log']:
            with self.subTest(kind=kind):
                slots=threading.BoundedSemaphore(1)
                with patch.object(change,'_SLOTS',slots),patch.object(change._EXECUTOR,'submit') as submit, \
                     patch.object(change.db,'claim_account_email_change',side_effect=OSError('db') if kind=='claim' else None,return_value=True), \
                     patch.object(change,'_append_log',side_effect=OSError('log full')):
                    try:change.enqueue(1,'outlook')
                    except OSError:pass
                    self.assertTrue(slots.acquire(blocking=False));slots.release()
                    submit.assert_not_called()

    def test_twofa_claim_and_log_errors_do_not_leak_outstanding(self):
        for kind in ['claim','log']:
            with self.subTest(kind=kind):
                with patch.object(twofa,'_OUTSTANDING',0),patch.object(twofa._email_cfg,'USE_EMAIL_SERVICE',True), \
                     patch.object(twofa.db,'claim_account_totp_setup',side_effect=OSError('db') if kind=='claim' else None,return_value=True), \
                     patch.object(twofa,'_append_log',side_effect=OSError('log full')),patch.object(twofa._EXECUTOR,'submit') as submit:
                    try:twofa.enqueue_account_totp_setup(account_id=1,email='user1@example.test',access_token='fixture')
                    except OSError:pass
                    self.assertEqual(twofa._OUTSTANDING,0)
                    submit.assert_not_called()

    def test_deletion_rolls_back_account_if_credential_delete_fails(self):
        with db.closing(db._sqlite_conn()) as conn,conn:
            conn.execute("INSERT INTO codex_agent_accounts(account_id,email,filename,created_at,updated_at,payload) VALUES(1,'user1@example.test','fixture','now','now','{}')")
            conn.execute("CREATE TRIGGER fail_agent_delete BEFORE DELETE ON codex_agent_accounts BEGIN SELECT RAISE(ABORT,'disk failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):db.delete_account(1)
        self.assertIsNotNone(db.get_account(1))

    def test_stale_generations_cannot_start_or_complete_new_claim(self):
        cases=[(db.claim_account_codex_agent,db.mark_account_codex_agent_running,db.update_account_codex_agent,'codex_agent'),
               (db.claim_account_extract,db.mark_account_extract_running,db.update_account_extract,'extract_link'),
               (db.claim_account_totp_setup,db.mark_account_totp_setup_running,db.update_account_totp_secret,'totp_setup')]
        for claim,mark,finish,prefix in cases:
            with self.subTest(prefix=prefix):
                self.assertTrue(claim(1,run_id='old'))
                with db._LOCK,db._account_for_update(1) as row:row[prefix+'_status']='failed'
                self.assertTrue(claim(1,run_id='new'))
                self.assertFalse(mark(1,run_id='old'))
                self.assertFalse(finish(1,{'ok':True},expected_run_id='old'))
                self.assertEqual(db.get_account(1)[prefix+'_status'],'queued')
                self.assertTrue(mark(1,run_id='new'))
        self.assertTrue(db.claim_account_email_change(1,'outlook',run_id='old'))
        with db._LOCK,db._account_for_update(1) as row:row['email_change_status']='failed'
        self.assertTrue(db.claim_account_email_change(1,'outlook',run_id='new'))
        self.assertFalse(db.finish_account_email_change(1,ok=True,new_email='wrong@example.test',expected_run_id='old'))
        self.assertEqual(db.get_account(1)['email'],'user1@example.test')

    def test_twofa_cancelled_future_returns_outstanding(self):
        future=Future()
        with patch.object(twofa,'_OUTSTANDING',0),patch.object(twofa._email_cfg,'USE_EMAIL_SERVICE',True), \
             patch.object(twofa,'_append_log'),patch.object(twofa._EXECUTOR,'submit',return_value=future):
            result=twofa.enqueue_account_totp_setup(account_id=1,email='user1@example.test',access_token='fixture')
            self.assertTrue(result['accepted']);self.assertEqual(twofa._OUTSTANDING,1)
            self.assertTrue(future.cancel());self.assertEqual(twofa._OUTSTANDING,0)
        self.assertEqual(db.get_account(1)['totp_setup_status'],'failed')

    def test_email_change_cancelled_future_returns_slot(self):
        future=Future();slots=threading.BoundedSemaphore(1)
        with patch.object(change,'_SLOTS',slots),patch.object(change,'_append_log'),patch.object(change._EXECUTOR,'submit',return_value=future):
            self.assertTrue(change.enqueue(1,'outlook')['accepted'])
            self.assertTrue(future.cancel());self.assertTrue(slots.acquire(blocking=False));slots.release()
        self.assertEqual(db.get_account(1)['email_change_status'],'failed')

    def test_twofa_completion_log_failure_preserves_success_and_secret(self):
        self.assertTrue(db.claim_account_totp_setup(1))
        session=Mock(proxy='',proxy_target='',device_id='fixture')
        def log(email,message,**kw):
            if '完成：secret=' in message:raise OSError('log full')
        with patch.object(twofa,'_LOG_DIR',self.root/'logs'),patch.object(twofa,'_RUNNING',set()),patch.object(twofa,'_OUTSTANDING',1), \
             patch.object(twofa,'_resolve_twofa_proxy',return_value=(None,None,'pool')),patch.object(twofa,'BrowserSession',return_value=session), \
             patch.object(twofa,'_restore_registration_enrollment',return_value=False),patch.object(twofa,'setup_2fa',return_value='FIXTURESECRET'), \
             patch.object(twofa,'_append_log',side_effect=log),patch.object(twofa,'close_browser_session'):
            result=twofa._run_twofa(account_id=1,email='user1@example.test',access_token='fixture',proxy=None,trigger='test')
        self.assertTrue(result['ok']);self.assertEqual(db.get_account(1)['totp_setup_status'],'success')
        self.assertEqual(db.get_account(1)['totp_secret'],'FIXTURESECRET')

    def test_plain_text_payload_cannot_start_default_registration(self):
        self.assertEqual(self.client().post('/api/jobs',data='bad payload',content_type='text/plain').status_code,400)
        self.registration_submit.assert_not_called()

    def test_local_active_claim_cannot_be_reclaimed_due_to_old_db_timestamp(self):
        for module,enqueue,prefix,extra in [(agent,agent.enqueue_account_codex_agent,'codex_agent',{}),
                                            (extract,extract.enqueue_account_extract,'extract_link',{'cdk':'fixture'})]:
            with self.subTest(prefix=prefix):
                future=Future();slots=threading.BoundedSemaphore(2)
                with patch.object(module,'_QUEUE_SLOTS',slots),patch.object(module._EXECUTOR,'submit',return_value=future) as submit:
                    self.assertTrue(enqueue(account_id=1,email='user1@example.test',access_token='fixture',**extra)['accepted'])
                    with db._LOCK,db._account_for_update(1) as row:row[prefix+'_queued_at']='2000-01-01'
                    self.assertTrue(enqueue(account_id=1,email='user1@example.test',access_token='fixture',**extra)['busy'])
                    self.assertEqual(submit.call_count,1)
                    self.assertTrue(future.cancel())
                    self.assertTrue(slots.acquire(False));self.assertTrue(slots.acquire(False));slots.release();slots.release()

    def test_keepalive_sse_cannot_extend_overall_deadline(self):
        response=Mock(status_code=200)
        response.iter_lines.return_value=iter([b': keepalive']*3)
        session=Mock();session.get.return_value=response
        with patch.object(extract,'_session',return_value=session),patch.object(extract,'_int_setting',return_value=1), \
             patch.object(extract,'_api_base',return_value='https://fixture.invalid'),patch.object(extract.time,'monotonic',side_effect=[0,0,2]):
            with self.assertRaisesRegex(TimeoutError,'总等待时间'):
                list(extract._iter_sse_events(job_id='fixture',cdk='fixture'))
        session.close.assert_called_once()

    def test_extract_progress_log_retention_is_bounded(self):
        self.assertTrue(db.claim_account_extract(1))
        def events(**kw):
            for i in range(400):yield 'log',{'message':str(i)}
            yield 'result',{'result':{'long_url':'https://fixture.invalid/link'}}
        slots=threading.BoundedSemaphore(1);slots.acquire()
        with patch.object(extract,'_QUEUE_SLOTS',slots),patch.object(extract,'_create_extract_job',return_value={'job_id':'fixture'}), \
             patch.object(extract,'_iter_sse_events',side_effect=events):
            result=extract._run_extract(account_id=1,email='user1@example.test',access_token='fixture',link_type='pix',cdk='fixture',trigger='test')
        self.assertTrue(result['ok']);self.assertEqual(len(result['logs']),200)
        self.assertEqual((result['logs'][0],result['logs'][-1]),('200','399'))

    def test_outlook_imap_claim_and_release_do_not_scan_or_rewrite_pools(self):
        db._save_outlook([{'id':1,'email':'pool@example.test','status':'available','password':'fixture'}])
        db._save_imap_emails([{'id':2,'email':'pool@example.test','status':'available','password':'fixture'}])
        with patch.object(db,'_load_outlook',side_effect=AssertionError('full pool read')),patch.object(db,'_load_imap_emails',side_effect=AssertionError('full pool read')), \
             patch.object(db,'_save_outlook',side_effect=AssertionError('full pool write')),patch.object(db,'_save_imap_emails',side_effect=AssertionError('full pool write')), \
             patch.object(db,'_load_accounts',side_effect=AssertionError('full account read')):
            self.assertEqual(db.claim_next_outlook()['email'],'pool@example.test')
            self.assertIsNone(db.claim_next_outlook())
            self.assertEqual(db.claim_next_imap_email()['email'],'pool@example.test')
            self.assertTrue(db.release_unconsumed_outlook('pool@example.test'))
            db.release_imap_email('pool@example.test','disabled')
            self.assertIsNone(db.claim_next_imap_email())
            self.assertFalse(db.release_unconsumed_imap_email('pool@example.test'))
