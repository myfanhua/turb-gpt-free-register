"""仅停用通用 API 邮箱的注册步骤错误；假 HTTP 响应与临时 SQLite，不访问线上。"""
import unittest
from unittest.mock import patch

import main
from core import db, email_provider, openai_auth as auth
from tests import test_protocol_registration_alignment as alignment
from tests import test_codex_retry_performance as storage


def response(status=400, code='invalid_auth_step'):
    return alignment.Response(status, data={'error':{'code':code,'message':'Invalid authorization step.'}})


class RegisterUserErrorTests(unittest.TestCase):
    def test_exact_register_error_preserves_response_and_error_code(self):
        session = alignment.session()
        rejected = response()
        session.post.return_value = rejected
        with self.assertRaises(auth.RegistrationInvalidAuthStepError) as caught:
            auth.register_user(session, 'sample@example.test', 'PASSWORD_NOT_LOGGED', 'token')
        self.assertIs(caught.exception.response, rejected)
        self.assertIn('invalid_auth_step', str(caught.exception))
        self.assertNotIn('PASSWORD_NOT_LOGGED', str(caught.exception))
        session.post.assert_called_once()

    def test_other_statuses_and_codes_are_not_classified_as_this_error(self):
        for status, code in ((400,'other_error'), (403,'invalid_auth_step'),
                             (429,'invalid_auth_step'), (500,'invalid_auth_step'), (200,'invalid_auth_step')):
            with self.subTest(status=status,code=code):
                session = alignment.session()
                session.post.return_value = response(status, code)
                with self.assertRaises(Exception) as caught:
                    auth.register_user(session, 'sample@example.test', 'password', 'token')
                self.assertNotIsInstance(caught.exception, auth.RegistrationInvalidAuthStepError)

    def test_same_code_from_other_auth_steps_is_not_register_error(self):
        with self.assertRaises(Exception) as caught:
            auth.parse_auth_step_response(response(), 'email-otp/validate')
        self.assertNotIsInstance(caught.exception, auth.RegistrationInvalidAuthStepError)


class RegistrationFailurePolicyTests(unittest.TestCase):
    def setUp(self):
        email_provider.clear_acquired_email_context()
        self.addCleanup(email_provider.clear_acquired_email_context)
        alignment.RegistrationChainTests.setUp(self)
        self.patches['generate_registration_password'].return_value = 'FAKE_REGISTRATION_PASSWORD'

    def run_failure(self, source, rejected):
        self.release.reset_mock()
        self.release.return_value = source
        self.patches['BrowserSession'].return_value.post.reset_mock()
        self.patches['BrowserSession'].return_value.post.return_value = rejected
        self.patches['register_user'].side_effect = auth.register_user
        with patch.object(email_provider, 'resolve_email_source', return_value=source):
            result = alignment.RegistrationChainTests.run_registration(self)
        self.patches['BrowserSession'].return_value.post.assert_called_once()
        self.assertNotIn('MagicMock', result['error'])
        return result

    def test_generic_api_invalid_auth_step_is_disabled_not_recycled(self):
        result = self.run_failure('generic_api', response())
        self.assertFalse(result['success'])
        self.assertIn('invalid_auth_step', result['error'])
        self.release.assert_called_once()
        self.assertEqual(self.release.call_args.kwargs['status'], 'disabled')
        self.assertEqual(result['email_disposition']['source'], 'generic_api')
        self.assertTrue(result['email_disposition']['applied'])
        self.patches['checkpoint_registration_password'].assert_not_called()
        self.patches['create_account'].assert_not_called()
        self.patches['save_account_data'].assert_not_called()

    def test_other_email_providers_keep_existing_recycling_policy(self):
        for source in ('outlook','imap','gptmail','remail','cloudflare'):
            with self.subTest(source=source), patch.object(main._email_cfg, 'EMAIL_SOURCE', 'generic_api'):
                result = self.run_failure(source, response())
                self.assertFalse(result['success'])
                self.release.assert_called_once()
                self.assertEqual(self.release.call_args.kwargs['status'], 'available')

    def test_other_generic_api_http_errors_are_not_disabled(self):
        for status, code in ((400,'other_error'),(403,'invalid_auth_step'),
                             (429,'invalid_auth_step'),(500,'invalid_auth_step')):
            with self.subTest(status=status,code=code):
                result = self.run_failure('generic_api', response(status,code))
                self.assertFalse(result['success'])
                self.assertEqual(self.release.call_args.kwargs['status'], 'available')

    def test_transport_failure_is_not_disabled(self):
        self.patches['register_user'].side_effect = TimeoutError('request timed out')
        with patch.object(email_provider, 'resolve_email_source', return_value='generic_api'):
            result = alignment.RegistrationChainTests.run_registration(self)
        self.assertFalse(result['success'])
        self.assertEqual(self.release.call_args.kwargs['status'], 'available')


class GenericApiPoolDisabledTests(unittest.TestCase):
    def setUp(self):
        storage.CodexRetryPerformanceTests.setUp(self)

    def test_disabled_email_survives_worker_cleanup_and_cannot_be_claimed(self):
        email = 'pool-unused@example.test'
        db._save_generic_api_emails([{'id':1,'email':email,'code_url':'https://mail.example/code',
                                     'status':'used'}])
        self.assertEqual(email_provider.resolve_email_source(email), 'generic_api')
        email_provider.release_email(email, status='disabled', note='invalid_auth_step')
        self.assertFalse(email_provider.release_email_if_unconsumed(email, note='worker cleanup'))
        row = db.get_generic_api_email_by_email(email)
        self.assertEqual(row['status'], 'disabled')
        self.assertEqual(row['note'], 'invalid_auth_step')
        self.assertIsNone(db.claim_next_generic_api_email())


if __name__ == '__main__':
    unittest.main()
