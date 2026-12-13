"""403 无效 API Key 立即退出并停用本任务邮箱；假 HTTP 和临时 SQLite。"""
from contextlib import contextmanager
import json
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import main
from core import email_provider as provider, generic_api_mail_client as mail
from core import registration_service as service, db
from tests import test_protocol_registration_alignment as alignment
from tests import test_generic_api_mailbox_ownership as ownership


@contextmanager
def poll_response(status=403, body=None, email='a@example.com'):
    if body is None:
        body = {'error': '无效的 API Key', 'success': False}
    response = SimpleNamespace(status_code=status, text=json.dumps(body, ensure_ascii=False))
    session = MagicMock()
    session.get.return_value = response
    account = mail.GenericApiEmailAccount(email=email, code_url='https://mail.example/code')
    clock = [0.0]
    def sleep(seconds):
        clock[0] += seconds
    with patch.object(mail, 'get_account_context', return_value=account), \
         patch.object(mail, '_new_http_session', return_value=session), \
         patch.object(mail._email_cfg, 'GENERIC_API_PROXY', ''), \
         patch.object(mail.time, 'time', side_effect=lambda: clock[0]), \
         patch.object(mail, '_task_sleep', side_effect=sleep) as sleeping:
        yield session, sleeping


def fetch(email='a@example.com'):
    return mail.fetch_latest_otp(email, max_wait=3, poll_interval=1, settle_seconds=0)


class InvalidKeyPollingTests(unittest.TestCase):
    def test_invalid_key_stops_immediately_without_timeout_or_sleep(self):
        for message in ('无效的 API Key', 'Invalid API Key'):
            with self.subTest(message=message), poll_response(body={'error': message, 'success': False}) as (session, sleeping):
                with self.assertRaises(mail.GenericApiMailError) as caught:
                    fetch()
                self.assertNotIn('超时', str(caught.exception))
                self.assertIn('HTTP 403', str(caught.exception))
                session.get.assert_called_once()
                sleeping.assert_not_called()

    def test_unrelated_failures_keep_polling_instead_of_disabling(self):
        for status, body in [(403, {'error':'Forbidden'}), (429, {'error':'无效的 API Key'}),
                             (500, {'error':'无效的 API Key'}), (403, ['无效的 API Key']),
                             (200, {'success':False})]:
            with self.subTest(status=status, body=body), poll_response(status, body) as (session, sleeping):
                with self.assertRaisesRegex(mail.GenericApiMailError, '超时'):
                    fetch()
                self.assertGreater(session.get.call_count, 1)
                self.assertGreater(sleeping.call_count, 0)

    def test_plain_forbidden_page_is_not_an_invalid_key(self):
        with poll_response() as (session, sleeping):
            session.get.return_value.text = '<html>Forbidden: invalid API key</html>'
            with self.assertRaisesRegex(mail.GenericApiMailError, '超时'):
                fetch()
            self.assertGreater(session.get.call_count, 1)

    def test_valid_otp_still_returns(self):
        with poll_response(200, {'code':'123456'}) as (session, sleeping):
            self.assertEqual(fetch(), '123456')
            session.get.assert_called_once()
            sleeping.assert_not_called()


class InvalidKeyRegistrationTests(unittest.TestCase):
    def setUp(self):
        provider.clear_acquired_email_context()
        self.addCleanup(provider.clear_acquired_email_context)
        alignment.RegistrationChainTests.setUp(self)
        self.patches['generate_registration_password'].return_value = 'FAKE_PASSWORD'
        self.patches['wait_for_otp'].side_effect = lambda *args, **kwargs: fetch()

    def test_disable_wins_over_saved_password_checkpoint(self):
        with poll_response(), patch.object(provider, 'resolve_email_source', return_value='generic_api'):
            result = alignment.RegistrationChainTests.run_registration(self, otp=None)
        self.assertFalse(result['success'])
        self.patches['checkpoint_registration_password'].assert_called_once()
        self.release.assert_called_once()
        self.assertEqual(self.release.call_args.kwargs['status'], 'disabled')
        self.assertIn('API Key', self.release.call_args.kwargs['note'])
        self.assertTrue(result['email_disposition']['applied'])
        self.patches['resend_registration_otp'].assert_not_called()
        self.patches['validate_email_otp'].assert_not_called()


class InvalidKeyWorkerPersistenceTests(unittest.TestCase):
    def setUp(self):
        ownership.GenericApiMailboxOwnershipTests.setUp(self)

    def test_failed_first_write_retries_with_correct_reason_and_no_recycling(self):
        writes = ownership.GenericApiMailboxOwnershipTests.prepare_registration(self, failures=1)
        self.patches['register_user'].side_effect = None
        self.patches['register_user'].return_value = {'continue_url':'/api/accounts/email-otp/send'}
        self.patches['wait_for_otp'].side_effect = lambda *args, **kwargs: fetch(self.email)
        with poll_response(email=self.email):
            result = main.run_registration(None, 'Fake', '1990-01-01')
        self.assertIn('email_disposition', result)
        self.assertFalse(result['email_disposition']['applied'])
        ownership.GenericApiMailboxOwnershipTests.run_worker_result(self, result)
        self.assertEqual(writes, ['disabled', 'disabled'])
        row = db.get_generic_api_email_by_email(self.email)
        self.assertEqual(row['status'], 'disabled')
        self.assertIn('API Key', row['note'])
        self.assertNotIn('invalid_auth_step', row['note'])
        self.assertIsNone(db.claim_next_generic_api_email())
