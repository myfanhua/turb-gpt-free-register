"""外层重试不能吞 Codex 停止，也不能重试带 HTTP 字样的参数错误。"""
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock,patch
import requests
from core import openai_auth as auth,codex_oauth as codex
from core.codex_retry_service import CodexRetryStopped
from core.registration_service import StopRequested
from tests import test_socks_connect_retry as fixture


class SocksOuterRetryStopAuditTests(unittest.TestCase):
    def test_typed_stops_and_parameter_errors_override_response_and_keyword_heuristics(self):
        for error in (CodexRetryStopped(fixture.ERROR),StopRequested('proxy HTTP 403'),
                      ValueError('invalid proxy URL HTTP 403'),TypeError('bad SSL parameter status=429')):
            with self.subTest(error=type(error).__name__):
                error.response=SimpleNamespace(status_code=403)
                self.assertFalse(auth._is_transient_network_error(error))
                self.assertFalse(auth._is_retryable_authorize_error(error))

    def test_all_outer_wrappers_propagate_codex_stop_exactly_once(self):
        wrappers=[lambda fn:auth._request_with_proxy_retry(MagicMock(),'auth',fn),
                  lambda fn:auth._request_with_proxy_retry(MagicMock(),'OTP',fn,retry_http=False),
                  lambda fn:codex._with_auth_navigation_retry(MagicMock(),'Codex',fn),
                  lambda fn:codex._with_net_retry('Codex',fn)]
        for wrapper in wrappers:
            with self.subTest(wrapper=wrapper),patch.object(auth,'_interruptible_sleep') as pause,patch.object(codex,'_interruptible_sleep') as codex_pause:
                error=CodexRetryStopped('proxy connection reset HTTP 403');fn=MagicMock(side_effect=error)
                with self.assertRaises(CodexRetryStopped) as caught:wrapper(fn)
                self.assertIs(caught.exception,error);fn.assert_called_once()
                pause.assert_not_called();codex_pause.assert_not_called()

    def test_stop_during_inner_socks_backoff_does_not_restart_outer_codex_request(self):
        fixture.SocksConnectRetryTests.setUp(self)
        self.s.session.post.side_effect=requests.ConnectionError(fixture.ERROR)
        stop=CodexRetryStopped('stopped after proxy failure HTTP 403');self.sleep.side_effect=stop
        with patch.object(codex,'_interruptible_sleep') as outer_pause:
            with self.assertRaises(CodexRetryStopped) as caught:
                codex._with_auth_navigation_retry(self.s,'Codex',lambda:self.s.post('https://auth.openai.com/log-in'))
        self.assertIs(caught.exception,stop)
        self.s.session.post.assert_called_once()
        self.sleep.assert_called_once_with(1)
        outer_pause.assert_not_called()
