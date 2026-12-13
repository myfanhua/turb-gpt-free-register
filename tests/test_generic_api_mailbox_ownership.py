"""通用 API 领取归属、停用重试、单行事务回归；全部使用临时库和假 HTTP。"""
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from unittest.mock import patch

import main
from core import db, email_provider as provider, generic_api_mail_client as client
from core import registration_service as service, openai_auth as auth
from tests import test_codex_retry_performance as storage
from tests import test_protocol_registration_alignment as alignment
from tests import test_generic_api_invalid_auth_step as errors


class GenericApiMailboxOwnershipTests(unittest.TestCase):
    def setUp(self):
        storage.CodexRetryPerformanceTests.setUp(self)
        self.email = 'owner@example.test'
        provider.clear_acquired_email_context()
        self.addCleanup(provider.clear_acquired_email_context)
        self.addCleanup(lambda: client._CONTEXT_CACHE.pop(self.email, None))
        self.stack.enter_context(patch.multiple(service, _ACTIVE_JOBS=set(), _STOP_EVENTS={}, _THREAD_CTX=threading.local()))
        db._save_generic_api_emails([{'id':1,'email':self.email,'code_url':'https://mail.example/code',
                                     'status':'available','note':'original','custom':'keep'}])
        db._save_imap_emails([{'id':2,'email':self.email,'imap_password':'FAKE','imap_server':'imap.example.test',
                              'imap_port':993,'status':'disabled'}])

    def prepare_registration(self, failures=0):
        resolve, release = provider.resolve_email_source, provider.release_email
        original_write = db.release_generic_api_email
        alignment.RegistrationChainTests.setUp(self)
        active = ExitStack()
        self.addCleanup(active.close)
        active.enter_context(patch.object(provider, 'resolve_email_source', side_effect=resolve))
        active.enter_context(patch.object(provider, 'release_email', side_effect=release))
        active.enter_context(patch.object(main._email_cfg, 'EMAIL_SOURCE', 'generic_api'))
        self.patches['generate_registration_password'].return_value = 'FAKE_PASSWORD'
        self.patches['register_user'].side_effect = auth.register_user
        self.patches['BrowserSession'].return_value.post.return_value = errors.response()
        writes = []
        def write(*args, **kwargs):
            writes.append(kwargs['status'])
            if len(writes) <= failures:
                raise OSError('injected transient write failure')
            return original_write(*args, **kwargs)
        active.enter_context(patch.object(db, 'release_generic_api_email', side_effect=write))
        return writes

    def run_worker_result(self, result, *, stop=False):
        job = db.create_job('generic_api')
        def registration(**kwargs):
            if stop:
                service._STOP_EVENTS[job['id']].set()
            return result
        with patch.object(main, 'run_registration', side_effect=registration), \
             patch.object(service, '_prepare_registration_args', return_value=(None,'Fake','1990-01-01')), \
             patch.object(service, '_release_unconsumed_job_email', side_effect=AssertionError('must never recycle disable intent')):
            service._run_one_job(job['id'], job['log_file'])
        return db.get_job(job['id'])

    def test_actual_generic_claim_does_not_modify_duplicate_imap_record(self):
        writes = self.prepare_registration()
        result = main.run_registration(None,'Fake','1990-01-01')
        self.assertFalse(result['success'])
        self.assertEqual(result['email_context']['source'],'generic_api')
        self.assertEqual(result['email_context']['pool_id'],1)
        self.assertTrue(result['email_context']['claim_token'])
        self.assertEqual(db.get_generic_api_email_by_email(self.email)['status'],'disabled')
        self.assertEqual(db.get_imap_email_by_email(self.email)['status'],'disabled')
        self.assertTrue(result['email_disposition']['applied'])
        self.assertEqual(provider.get_acquired_email_context(self.email),{})
        self.run_worker_result(result)
        self.assertEqual(writes,['disabled'])

    def test_outlook_acquisition_is_not_misidentified_as_generic(self):
        self.prepare_registration()
        db._save_outlook([{'id':3,'email':self.email,'password':'FAKE','client_id':'FAKE',
                           'refresh_token':'FAKE','status':'used'}])
        with patch.object(provider,'_pick_from_source',return_value=self.email):
            provider.acquire_email_from_source('outlook')
        result = main.run_registration(self.email,'Fake','1990-01-01')
        self.assertFalse(result['success'])
        self.assertNotIn('email_disposition',result)
        self.assertEqual(db.get_outlook_by_email(self.email)['status'],'available')
        self.assertEqual(db.get_generic_api_email_by_email(self.email)['status'],'available')
        self.assertEqual(db.get_imap_email_by_email(self.email)['status'],'disabled')

    def test_disable_write_failure_is_retried_without_available_recycling(self):
        writes = self.prepare_registration(failures=1)
        result = main.run_registration(None,'Fake','1990-01-01')
        self.assertFalse(result['email_disposition']['applied'])
        self.assertEqual(db.get_generic_api_email_by_email(self.email)['status'],'used')
        job = self.run_worker_result(result)
        self.assertEqual(job['status'],'failed')
        self.assertEqual(writes,['disabled','disabled'])
        self.assertTrue(result['email_disposition']['applied'])
        self.assertEqual(db.get_generic_api_email_by_email(self.email)['status'],'disabled')
        self.assertEqual(db.get_imap_email_by_email(self.email)['status'],'disabled')

    def test_persistent_write_failure_keeps_mailbox_quarantined(self):
        writes = self.prepare_registration(failures=100)
        result = main.run_registration(None,'Fake','1990-01-01')
        self.run_worker_result(result)
        self.assertEqual(writes,['disabled','disabled'])
        self.assertFalse(result['email_disposition']['applied'])
        self.assertEqual(db.get_generic_api_email_by_email(self.email)['status'],'used')
        self.assertIsNone(db.claim_next_generic_api_email())

    def test_stop_at_job_finish_cannot_undo_pending_disable(self):
        self.prepare_registration(failures=1)
        result = main.run_registration(None,'Fake','1990-01-01')
        job = self.run_worker_result(result,stop=True)
        self.assertEqual(job['status'],'stopped')
        self.assertEqual(db.get_generic_api_email_by_email(self.email)['status'],'disabled')

    def test_old_claim_cannot_disable_reimported_or_reclaimed_mailbox(self):
        provider.acquire_email_from_source('generic_api')
        old = provider.get_acquired_email_context(self.email)
        with closing(db._sqlite_conn()) as conn, conn:
            conn.execute('DELETE FROM email_pool WHERE id=1')
        db._save_generic_api_emails([{'id':1,'email':self.email,'code_url':'https://new.example/code','status':'available'}])
        provider.acquire_email_from_source('generic_api')
        new = provider.get_acquired_email_context(self.email)
        self.assertNotEqual(old['claim_token'],new['claim_token'])
        with self.assertRaises(LookupError):
            provider.release_email(self.email,status='disabled',context=old)
        self.assertFalse(provider.release_email_if_unconsumed(self.email,context=old))
        row = db.get_generic_api_email_by_email(self.email)
        self.assertEqual(row['status'],'used')
        self.assertEqual(row['claim_token'],new['claim_token'])
        self.assertEqual(provider.get_acquired_email_context(self.email),new)
        self.assertEqual(client._CONTEXT_CACHE[self.email].claim_token,new['claim_token'])

    def test_deleted_mailbox_release_clears_only_stale_client_cache(self):
        provider.acquire_email_from_source('generic_api')
        with closing(db._sqlite_conn()) as conn, conn:
            conn.execute('DELETE FROM email_pool WHERE id=1')
        self.assertFalse(client.release_account(self.email,status='disabled'))
        self.assertNotIn(self.email,client._CONTEXT_CACHE)

    def test_callback_failure_cleanup_preserves_exact_provider(self):
        self.prepare_registration()
        def failed_callback(email):
            raise RuntimeError('callback write failed')
        result = main.run_registration(None,'Fake','1990-01-01',on_email_acquired=failed_callback)
        self.assertFalse(result['success'])
        self.assertEqual(db.get_generic_api_email_by_email(self.email)['status'],'available')
        self.assertEqual(db.get_imap_email_by_email(self.email)['status'],'disabled')
        self.assertEqual(result['email_context']['pool_id'],1)

    def test_binding_is_thread_local_and_new_acquisition_replaces_it(self):
        barrier = threading.Barrier(2)
        def acquire(source):
            provider.acquire_email_from_source(source)
            barrier.wait(timeout=5)
            return provider.resolve_email_source(self.email)
        with patch.object(provider,'_pick_from_source',return_value=self.email), \
             patch.object(provider,'_registered_email_source',side_effect=AssertionError('must use claim binding')):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(acquire,source) for source in ('generic_api','outlook')]
                self.assertEqual([f.result(timeout=5) for f in futures],['generic_api','outlook'])
        self.assertEqual(provider.get_acquired_email_context(self.email),{})

    def test_hot_paths_use_only_single_row_writes_and_preserve_other_rows(self):
        db._save_generic_api_emails([{'id':i,'email':f'row{i}@example.test','code_url':f'https://mail.example/{i}',
                                     'status':'available','note':'keep','custom':'metadata'} for i in range(1,1001)])
        before = db.get_generic_api_email_by_email('row1000@example.test')
        statements=[]
        connect=db._sqlite_conn
        def traced():
            conn=connect();conn.set_trace_callback(statements.append);return conn
        with patch.object(db,'_sqlite_conn',side_effect=traced), \
             patch.object(db,'_load_generic_api_emails',side_effect=AssertionError('full pool load')), \
             patch.object(db,'_save_generic_api_emails',side_effect=AssertionError('full pool rewrite')), \
             patch.object(db,'_load_accounts',side_effect=AssertionError('full accounts load')):
            row = db.claim_next_generic_api_email()
            self.assertEqual(row['id'],1)
            self.assertTrue(db.release_generic_api_email(row['email'],status='disabled',pool_id=row['id'],claim_token=row['claim_token']))
            self.assertFalse(db.release_unconsumed_generic_api_email(row['email'],pool_id=row['id'],claim_token=row['claim_token']))
            row2 = db.claim_next_generic_api_email()
            self.assertTrue(db.release_unconsumed_generic_api_email(row2['email'],pool_id=row2['id'],claim_token=row2['claim_token']))
        self.assertEqual(sum(sql.startswith('UPDATE email_pool ') for sql in statements),4)
        self.assertFalse(any(sql.startswith(('DELETE FROM email_pool','INSERT INTO email_pool')) for sql in statements))
        self.assertEqual(db.get_generic_api_email_by_email('row1000@example.test'),before)
        changed = db.get_generic_api_email_by_email('row1@example.test')
        self.assertEqual(changed['custom'],'metadata')

    def test_transaction_failure_rolls_back_and_parallel_claims_are_unique(self):
        before = db.get_generic_api_email_by_email(self.email)
        with patch.object(db,'_generic_api_email_line',side_effect=RuntimeError('injected write failure')):
            with self.assertRaises(RuntimeError):
                db.release_generic_api_email(self.email,status='disabled')
        self.assertEqual(db.get_generic_api_email_by_email(self.email),before)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results=list(pool.map(lambda _:db.claim_next_generic_api_email(),range(12)))
        self.assertEqual(sum(row is not None for row in results),1)


if __name__=='__main__':
    unittest.main()
