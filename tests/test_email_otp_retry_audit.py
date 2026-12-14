"""网络重试不能重复永久参数错误，也不能因非法退避配置无限等待。"""
import math
import unittest
from unittest.mock import MagicMock, patch
import requests
from core import openai_auth as auth
from tests import test_protocol_registration_alignment as alignment


class OtpRetryAuditTests(unittest.TestCase):
    def test_permanent_parameter_errors_with_network_words_do_not_retry(self):
        for error in (TypeError('unsupported proxy parameter'),ValueError('invalid SSL option'),
                      requests.exceptions.InvalidProxyURL('Please check proxy URL. It is malformed.')):
            with self.subTest(error=type(error).__name__):
                session=MagicMock();session.post.side_effect=error
                with patch.object(auth,'_proxy_retry_config',return_value=(3,0)),patch.object(auth,'_interruptible_sleep') as wait:
                    with self.assertRaises(type(error)) as caught:auth.validate_email_otp(session,'123456')
                self.assertIs(caught.exception,error)
                session.post.assert_called_once();wait.assert_not_called()
                self.assertFalse(auth._is_transient_network_error(error))

    def test_bad_attempts_fall_back_and_valid_limits_are_preserved(self):
        for raw,expected in [('bad',3),(None,3),(float('inf'),3),(0,1),(4,4)]:
            with self.subTest(raw=raw),patch.object(auth._protocol_cfg,'OPENAI_PROXY_RETRY_MAX_ATTEMPTS',raw):
                self.assertEqual(auth._proxy_retry_config()[0],expected)

    def test_delay_is_finite_and_bad_values_fall_back(self):
        for raw,expected in [(float('inf'),1.0),(float('-inf'),1.0),(float('nan'),1.0),
                             ('bad',1.0),(None,1.0),(-1,0.0),(0.5,0.5)]:
            with self.subTest(raw=raw),patch.object(auth._protocol_cfg,'OPENAI_PROXY_RETRY_DELAY',raw):
                delay=auth._proxy_retry_config()[1]
                self.assertTrue(math.isfinite(delay))
                self.assertEqual(delay,expected)

    def test_nonfinite_delay_never_reaches_backoff_sleep(self):
        session=MagicMock();session.post.side_effect=[requests.ConnectionError('broken pipe'),alignment.Response(data={'page':{'type':'about_you'}})]
        with patch.object(auth._protocol_cfg,'OPENAI_PROXY_RETRY_MAX_ATTEMPTS',3), \
             patch.object(auth._protocol_cfg,'OPENAI_PROXY_RETRY_DELAY',float('inf')), \
             patch.object(auth,'_interruptible_sleep') as wait:
            result=auth.validate_email_otp(session,'123456')
        self.assertEqual(result['page']['type'],'about_you')
        self.assertEqual(session.post.call_count,2)
        self.assertTrue(math.isfinite(wait.call_args.args[0]))
