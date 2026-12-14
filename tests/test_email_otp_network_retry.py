"""BrokenPipe OTP 提交有限重试；假 HTTP，不访问线上或创建真实账号。"""
import unittest
from unittest.mock import MagicMock, patch
import requests
from core import openai_auth as auth
from core.registration_service import StopRequested
from tests import test_protocol_registration_alignment as alignment


class EmailOtpNetworkRetryTests(unittest.TestCase):
    def setUp(self):
        self.session=MagicMock()
        self.session.get_auth_headers.return_value={'origin':'https://auth.openai.com','identity':'same'}
        self.response=alignment.Response(data={'page':{'type':'about_you'},'continue_url':'/about-you'})
        self.settings=patch.object(auth,'_proxy_retry_config',return_value=(3,1.0))
        self.settings.start();self.addCleanup(self.settings.stop)
        sleeper=patch.object(auth,'_interruptible_sleep')
        self.sleep=sleeper.start();self.addCleanup(sleeper.stop)

    def test_broken_pipe_retries_same_session_body_and_headers_with_backoff(self):
        self.session.post.side_effect=[requests.ConnectionError('wreq BrokenPipe stream closed'),BrokenPipeError('broken pipe'),self.response]
        result=auth.validate_email_otp(self.session,'123456','sentinel','so-token')
        self.assertEqual(result['page']['type'],'about_you')
        self.assertEqual(self.session.post.call_count,3)
        first=self.session.post.call_args_list[0]
        self.assertTrue(all(call==first for call in self.session.post.call_args_list))
        self.assertEqual(first.kwargs['headers']['openai-sentinel-token'],'sentinel')
        self.assertEqual(first.kwargs['headers']['openai-sentinel-so-token'],'so-token')
        self.assertNotIn('origin',first.kwargs['headers'])
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list],[1.0,2.0])
        self.assertEqual(self.session.reset_circuit_breaker.call_count,2)

    def test_exhaustion_is_bounded_and_preserves_last_network_error(self):
        last=requests.ConnectionError('broken pipe final')
        self.session.post.side_effect=[requests.ConnectionError('broken pipe'),requests.Timeout('timeout'),last]
        with self.assertRaises(requests.ConnectionError) as caught:
            auth.validate_email_otp(self.session,'123456')
        self.assertIs(caught.exception,last)
        self.assertEqual(self.session.post.call_count,3)
        self.assertEqual(self.sleep.call_count,2)

    def test_large_retry_configuration_still_caps_otp_at_three_attempts(self):
        self.session.post.side_effect=requests.ConnectionError('broken pipe')
        with patch.object(auth,'_proxy_retry_config',return_value=(100,0)):
            with self.assertRaises(requests.ConnectionError):auth.validate_email_otp(self.session,'123456')
        self.assertEqual(self.session.post.call_count,3)

    def test_http_otp_rejection_keeps_typed_error_and_does_not_network_retry(self):
        self.session.post.return_value=alignment.Response(400,data={'error':{'code':'wrong_email_otp_code'}})
        with self.assertRaises(auth.EmailOtpInvalidError):auth.validate_email_otp(self.session,'123456')
        self.session.post.assert_called_once();self.sleep.assert_not_called()

    def test_http_server_and_rate_limit_responses_are_not_blindly_replayed(self):
        for status in (403,409,429,500):
            with self.subTest(status=status):
                self.session.post.reset_mock();self.sleep.reset_mock()
                self.session.post.return_value=alignment.Response(status,data={'error':{'code':'invalid_state'}})
                with self.assertRaises(Exception):auth.validate_email_otp(self.session,'123456')
                self.session.post.assert_called_once();self.sleep.assert_not_called()

    def test_dead_account_and_business_rejection_do_not_retry(self):
        for response,exception in [(alignment.Response(403,data={'error':{'code':'account_deactivated'}}),auth.AccountUnusableError),
                                   (alignment.Response(200,data={'success':False}),RuntimeError)]:
            self.session.post.reset_mock();self.session.post.return_value=response
            with self.assertRaises(exception):auth.validate_email_otp(self.session,'123456')
            self.session.post.assert_called_once();self.sleep.assert_not_called()

    def test_stop_during_request_or_backoff_is_not_swallowed(self):
        for phase in ('request','backoff'):
            with self.subTest(phase=phase):
                self.session.post.reset_mock();self.sleep.reset_mock()
                self.session.post.side_effect=StopRequested('broken pipe proxy') if phase=='request' else requests.ConnectionError('broken pipe')
                self.sleep.side_effect=StopRequested('stop') if phase=='backoff' else None
                with self.assertRaises(StopRequested):auth.validate_email_otp(self.session,'123456')
                self.session.post.assert_called_once()


class RegistrationOtpRetryChainTests(unittest.TestCase):
    def setUp(self):
        alignment.RegistrationChainTests.setUp(self)

    def test_retry_does_not_recreate_account_password_or_refetch_email_otp(self):
        session=self.patches['BrowserSession'].return_value
        session.post.side_effect=[requests.ConnectionError('broken pipe'),alignment.Response(data={'page':{'type':'about_you'},'continue_url':'/about-you'})]
        self.patches['validate_email_otp'].side_effect=auth.validate_email_otp
        with patch.object(auth,'_proxy_retry_config',return_value=(3,0)),patch.object(auth,'_interruptible_sleep'):
            result=alignment.RegistrationChainTests.run_registration(self)
        self.assertTrue(result['success'])
        self.assertEqual(session.post.call_count,2)
        self.patches['register_user'].assert_called_once()
        self.patches['checkpoint_registration_password'].assert_called_once()
        self.patches['create_account'].assert_called_once()
        self.patches['wait_for_otp'].assert_not_called()
