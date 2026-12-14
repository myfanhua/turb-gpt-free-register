"""同一共享 HTTP 请求内的 SOCKS 握手失败重试，不调用真实代理。"""
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock,patch
import requests
from core.session import BrowserSession
from core import openai_auth as auth,codex_oauth as codex
from core.registration_service import StopRequested
from core.codex_retry_service import CodexRetryStopped

ERROR='is_proxy_connect error: wreq::Error { kind: Request, source: Error { kind: ProxyConnect, source: Some(Socks(GeneralSocksServerFailure)), connect_info: None } }'


class SocksConnectRetryTests(unittest.TestCase):
    def setUp(self):
        self.s=object.__new__(BrowserSession);self.s.session=MagicMock()
        self.s.device_id='same-device';self.s.proxy='socks5h://fake-proxy.example:9595'
        self.s._raise_if_circuit_open=MagicMock()
        self.s._attach_openai_target_headers_for_url=MagicMock(side_effect=lambda u,h:h)
        self.s._observe_response_for_circuit_breaker=MagicMock(side_effect=lambda r,u:r)
        self.s.get_auth_headers=MagicMock(return_value={'identity':'same'})
        self.response=SimpleNamespace(status_code=200,headers={},url='https://auth.openai.com/ok',
                                      json=lambda:{'page':{'type':'about_you'}},raise_for_status=lambda:None)
        sleeper=patch.object(auth,'_interruptible_sleep');self.sleep=sleeper.start();self.addCleanup(sleeper.stop)

    def test_get_retries_and_preserves_transport_headers_and_identity(self):
        raw=self.s.session;raw.get.side_effect=[requests.ConnectionError(ERROR),requests.ConnectionError(ERROR),self.response]
        result=self.s.get('https://chatgpt.com/auth/login',headers={'cookie':'same'},allow_redirects=True)
        self.assertIs(result,self.response);self.assertIs(self.s.session,raw)
        self.assertEqual(raw.get.call_count,3)
        self.assertTrue(all(c==raw.get.call_args_list[0] for c in raw.get.call_args_list))
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list],[1,2])
        self.assertEqual(self.s.device_id,'same-device')
        self.assertEqual(self.s.proxy,'socks5h://fake-proxy.example:9595')

    def test_codex_json_post_also_retries_without_rebuilding_payload(self):
        self.s.session.post.side_effect=[requests.ConnectionError(ERROR),self.response]
        result=codex._post_json(self.s,'https://auth.openai.com/api/accounts/password/verify',{'password':'FAKE'},referer='https://auth.openai.com/log-in/password')
        self.assertIs(result,self.response)
        self.assertEqual(self.s.session.post.call_count,2)
        self.assertEqual(*self.s.session.post.call_args_list)
        self.sleep.assert_called_once_with(1)

    def test_registration_and_codex_outer_loops_do_not_multiply_five_attempts(self):
        wrappers=[lambda fn:auth._request_with_proxy_retry(self.s,'preflight',fn),
                  lambda fn:auth._request_with_proxy_retry(self.s,'OTP',fn,retry_http=False),
                  lambda fn:codex._with_auth_navigation_retry(self.s,'authorize',fn),
                  lambda fn:codex._with_net_retry('transport',fn)]
        for wrapper in wrappers:
            with self.subTest(wrapper=wrapper):
                self.s.session.get.reset_mock();self.sleep.reset_mock()
                error=requests.ConnectionError(ERROR);self.s.session.get.side_effect=error
                with self.assertRaises(requests.ConnectionError) as caught:
                    wrapper(lambda:self.s.get('https://auth.openai.com/authorize'))
                self.assertIs(caught.exception,error)
                self.assertEqual(self.s.session.get.call_count,5)
                self.assertEqual([c.args[0] for c in self.sleep.call_args_list],[1,2,4,8])
                self.assertFalse(auth._is_transient_network_error(error))
                self.assertFalse(auth._is_retryable_authorize_error(error))

    def test_partial_connection_and_other_socks_failures_are_not_blindly_replayed(self):
        for message in (ERROR.replace('connect_info: None','connect_info: Some(Connected)'),
                        ERROR.replace('GeneralSocksServerFailure','AuthenticationFailed'),
                        'broken pipe',ERROR.replace('ProxyConnect','SendRequest')):
            self.s.session.post.reset_mock();self.sleep.reset_mock()
            self.s.session.post.side_effect=requests.ConnectionError(message)
            with self.assertRaises(requests.ConnectionError):self.s.post('https://auth.openai.com/api/accounts/user/register')
            self.s.session.post.assert_called_once();self.sleep.assert_not_called()

    def test_http_responses_and_typed_stops_do_not_trigger_proxy_retry(self):
        for error in (StopRequested(ERROR),CodexRetryStopped(ERROR),ValueError(ERROR)):
            self.s.session.post.reset_mock();self.s.session.post.side_effect=error
            with self.assertRaises(type(error)):self.s.post('https://auth.openai.com/api/accounts/user/register')
            self.s.session.post.assert_called_once();self.sleep.assert_not_called()
        self.s.session.post.side_effect=None;self.s.session.post.return_value=SimpleNamespace(status_code=403)
        self.assertEqual(self.s.post('https://auth.openai.com/api/accounts/user/register').status_code,403)
        self.sleep.assert_not_called()

    def test_stop_in_backoff_prevents_any_further_request(self):
        self.s.session.post.side_effect=requests.ConnectionError(ERROR)
        self.sleep.side_effect=StopRequested('stop')
        with self.assertRaises(StopRequested):self.s.post('https://auth.openai.com/api/accounts/user/register')
        self.s.session.post.assert_called_once()
