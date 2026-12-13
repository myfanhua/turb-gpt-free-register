"""所有取码适配器的终态错误和 HTTP 会话释放；假 HTTP，无外网。"""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests
from core import generic_api_mail_client as mail


def response(status=403, payload=None):
    if payload is None:
        payload = {'error':'无效的 API Key','success':False}
    return SimpleNamespace(status_code=status, text=json.dumps(payload), json=lambda:payload)


class GenericApiPollAuditTests(unittest.TestCase):
    def poll(self, session, *, yangyang=False, public=False):
        url = 'https://mail.example/messages/token/user@example.test' if yangyang else 'https://mail.example/code'
        if public:
            url = 'https://mail.example/api/public/inboxes/token'
        with patch.object(mail, '_new_http_session', return_value=session):
            return mail._fetch_poll_payload(proxy_url='', poll_url=url, email='user@example.test',
                                            headers={}, after_ts=None, is_yangyang=yangyang,
                                            public_inbox_api_url='https://mail.example/api/public/inboxes/token' if public else None)

    def test_all_adapters_propagate_invalid_key_without_more_requests(self):
        public_messages = {'mailbox':{'address':'user@example.test'}, 'messages':[{'id':'one', 'subject':'test', 'preview':''}]}
        yangyang_messages = {'items':[{'id':'one','subject':'test'}]}
        cases = [({}, [response()]),
                 ({'public':True}, [response()]),
                 ({'public':True}, [response(200, public_messages), response()]),
                 ({'yangyang':True}, [response()]),
                 ({'yangyang':True}, [response(200, yangyang_messages), response()]),
                 ({'yangyang':True}, [response(404, {}), response()])]
        for options, responses in cases:
            with self.subTest(options=options, responses=len(responses)):
                session = MagicMock()
                session.get.side_effect = responses
                with self.assertRaises(mail.GenericApiInvalidKeyError):
                    self.poll(session, **options)
                self.assertEqual(session.get.call_count, len(responses))

    def test_sessions_closed_after_success_empty_response_or_exception(self):
        for kind in ('success','empty','network','invalid_key'):
            with self.subTest(kind=kind):
                session = MagicMock()
                if kind == 'network':
                    session.get.side_effect = requests.ConnectionError('injected disconnect')
                else:
                    session.get.return_value = (response() if kind == 'invalid_key' else
                                                response(200, {'code':'123456'} if kind == 'success' else {}))
                try:
                    self.poll(session)
                except (requests.ConnectionError, mail.GenericApiInvalidKeyError):
                    pass
                session.close.assert_called_once()

    def test_plain_forbidden_is_not_a_terminal_key_error_on_page_adapters(self):
        for options in ({'public':True}, {'yangyang':True}):
            with self.subTest(options=options):
                session = MagicMock()
                session.get.return_value = response(403, {'error':'Forbidden'})
                result = self.poll(session, **options)
                self.assertIsNone(result[0])

    def test_details_use_the_same_session_not_extra_connections(self):
        session = MagicMock()
        session.get.side_effect = [response(200, {'items':[{'id':'one','subject':'ChatGPT verification code'}]}),
                                   response(200, {'subject':'ChatGPT verification code','body':'Your code is 123456'})]
        result = self.poll(session, yangyang=True)
        self.assertEqual(result[0][0], '123456')
        self.assertEqual(session.get.call_count, 2)
        session.close.assert_called_once()

    def test_public_inbox_missing_address_is_not_literal_none_mismatch(self):
        session = MagicMock()
        session.get.return_value = response(200, {'messages':[{'id':'one', 'verificationCodes':['123456']}]})
        result = self.poll(session, public=True)
        self.assertEqual(result[0][0], '123456')
