"""会话失效批次排除、持久化和手动清除；假 SMS/OAuth、临时 SQLite。"""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core import codex_oauth as oauth, codex_retry_service as retry, codex_batch_service as batch, db
from tests import test_codex_retry_performance as storage
from webui.app import create_app

MESSAGE = 'Your sign-in session is no longer valid. Please start over to continue.'
REASON = MESSAGE + ' invalid_request_error invalid_state https://auth.openai.com/log-in'


def response(status, text):
    payload = {'error':{'message':text, 'code':'invalid_state' if text==MESSAGE else 'other'}}
    return SimpleNamespace(status_code=status, text=json.dumps(payload), json=lambda:payload)


class PhoneInvalidSessionTests(unittest.TestCase):
    def test_send_and_validate_invalid_session_release_once_and_do_not_retry_numbers(self):
        for phase in ('send','validate'):
            with self.subTest(phase=phase), patch.object(oauth, '_check_stop_requested'), \
                 patch.object(oauth.sms_provider, '_http') as http, \
                 patch.object(oauth.sms_provider, 'acquire_number', return_value=('activation','447700900000')) as take, \
                 patch.object(oauth.sms_provider, 'cancel') as cancel, \
                 patch.object(oauth.sms_provider, 'complete') as complete, \
                 patch.object(oauth.sms_provider, 'set_status'), \
                 patch.object(oauth.sms_provider, 'wait_for_sms_code', return_value='123456'), \
                 patch.object(oauth, '_sleep_before_phone_retry') as sleep, \
                 patch.object(oauth._cfg, 'SMS_MAX_RETRIES', 5), \
                 patch.object(oauth, '_post_json', side_effect=([response(200,'ok')] if phase=='validate' else [])+[response(409,MESSAGE)]):
                with self.assertRaisesRegex(RuntimeError, 'invalid_state'):
                    oauth._do_phone_verification(MagicMock())
                take.assert_called_once()
                cancel.assert_called_once_with('activation',http.return_value)
                complete.assert_not_called()
                sleep.assert_not_called()
                http.return_value.close.assert_called_once()

    def test_not_all_409_or_invalid_state_errors_mean_excluded_account(self):
        for text,status in [('invalid_state',409), (MESSAGE,409), (REASON,500), ('invalid phone number',409)]:
            self.assertNotEqual(oauth._phone_failure_reason(text,status),'invalid_session')
        self.assertEqual(oauth._phone_failure_reason(REASON,409),'invalid_session')

    def test_entrypoint_preserves_typed_result(self):
        with patch('config.codex.CODEX_OAUTH_DRIVER','protocol'), \
             patch.object(oauth, 'BrowserSession'), \
             patch.object(oauth, '_codex_auth_url_source', side_effect=oauth.CodexInvalidSessionError(REASON)):
            result=oauth.run_codex_oauth('test@example.test',force=True)
        self.assertEqual(result['status'],'invalid_session')
        self.assertFalse(result['ok'])


class BatchExclusionTests(unittest.TestCase):
    def setUp(self):
        storage.CodexRetryPerformanceTests.setUp(self)
        self.stack.enter_context(patch.object(retry,'_LOG_DIR',self.root/'retry-logs'))
        self.stack.enter_context(patch.object(retry,'reload_settings'))
        self.options=dict(free_no_trial=False,never_succeeded=False)

    def mark(self,acc_id=1):
        return db.update_account_codex_status(f'user{acc_id}@example.test','invalid_session',REASON)

    def test_persistent_flag_not_overwritten_by_later_status_or_success(self):
        self.mark()
        for status in ('failed','retrying','stopped','success'):
            db.update_account_codex_status('user1@example.test',status,'later')
            self.assertTrue(db.get_account(1)['codex_batch_excluded'])
        row=db.get_account(1)
        self.assertEqual(row['codex_batch_excluded_reason'],REASON)
        self.assertTrue(row['codex_batch_excluded_at'])
        self.assertTrue(row['codex_ever_succeeded'])

    def test_candidates_exclude_and_manual_clear_restores_eligibility(self):
        self.mark()
        self.assertNotIn(1,[a['id'] for a in batch._candidates(self.options)])
        self.assertEqual(db.clear_codex_batch_exclusions([1]),1)
        self.assertIn(1,[a['id'] for a in batch._candidates(self.options)])
        self.assertEqual(db.get_account(1)['access_token'],'token')
        self.assertEqual(db.get_account(1)['totp_secret'],'secret')
        self.mark()
        self.assertTrue(db.get_account(1)['codex_batch_excluded'])

    def test_claim_rechecks_flag_after_candidate_was_loaded(self):
        account=next(batch._candidates(self.options))
        with batch.closing(batch._connect()) as conn,conn:
            bid=conn.execute("INSERT INTO codex_batches(status,target,workers,free_no_trial,never_succeeded,created_at) VALUES('running',1,1,0,0,'now')").lastrowid
        self.mark(account['id'])
        self.assertFalse(batch._claim(dict(self.options,id=bid),account))

    def test_worker_persists_invalid_session_and_queued_batch_rechecks_flag(self):
        email='user1@example.test'
        token=retry.reserve(email)
        with patch.object(oauth,'run_codex_oauth',return_value=dict(status='invalid_session',ok=False,message=REASON)) as run:
            retry.run_worker(email,reservation=token,batch_label='target batch',reload_config=False)
            self.assertTrue(db.get_account(1)['codex_batch_excluded'])
            token=retry.reserve(email)
            result=retry.run_worker(email,reservation=token,batch_label='queued batch',reload_config=False)
        self.assertEqual(result['status'],'skipped')
        self.assertEqual(run.call_count,1)
        self.assertFalse(retry.is_retrying(email))

    def test_paginated_safe_records_and_bulk_clear_without_full_collection_read(self):
        for i in range(1,56):self.mark(i)
        with patch.object(db,'_load_accounts',side_effect=AssertionError('full scan in Python')):
            first=db.codex_batch_exclusions(1,50);second=db.codex_batch_exclusions(2,50)
            self.assertEqual((first['total'],len(first['accounts']),len(second['accounts'])),(55,50,5))
            self.assertEqual(set(first['accounts'][0]),{'id','email','reason','marked_at'})
            self.assertEqual(db.clear_codex_batch_exclusions([1,2,2,99999]),2)
            self.assertEqual(db.codex_batch_exclusions()['total'],53)
        self.assertTrue(db.get_account(3)['codex_batch_excluded'])

    def test_api_validation_auth_and_old_bulk_exclusion(self):
        self.mark();app=create_app(auth_code='audit');client=app.test_client()
        self.assertEqual(client.get('/api/codex/batch-exclusions').status_code,401)
        self.assertEqual(client.post('/api/codex/batch-exclusions/clear',json={'account_ids':[1]}).status_code,401)
        client.environ_base['HTTP_X_AUTH_CODE']='audit'
        self.assertEqual(client.get('/api/codex/batch-exclusions').json['total'],1)
        for value in (None,[],{}, {'account_ids':[]},{'account_ids':[True]}, {'account_ids':['1']},
                      {'account_ids':[0]},{'account_ids':list(range(1,502))}):
            self.assertEqual(client.post('/api/codex/batch-exclusions/clear',json=value).status_code,400)
        for query in ('?page=0','?limit=101','?page=abc'):
            self.assertEqual(client.get('/api/codex/batch-exclusions'+query).status_code,400)
        with patch.object(retry,'reserve',side_effect=AssertionError('must not queue marked account')):
            result=client.post('/api/codex/retry-bulk',json={'account_ids':[1]})
        self.assertEqual(result.status_code,409)
        self.assertIn('排除',result.json['skipped'][0]['reason'])
        result=client.post('/api/codex/batch-exclusions/clear',json={'account_ids':[1,1,99999]})
        self.assertEqual(result.json['cleared'],1)
        self.assertEqual(client.get('/api/codex/batch-exclusions').json['total'],0)
