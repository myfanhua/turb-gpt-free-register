"""本地号池全程使用临时 SQLite 与假 HTTP，不触碰真实号码/接口。"""
import json
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from config import codex
from core import db, local_sms_pool as pool, sms_provider as sms
from webui.app import create_app
from webui import config_editor


class LocalSmsPoolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'pool.sqlite3'
        def connect():
            conn = sqlite3.connect(self.path, timeout=30)
            conn.row_factory = sqlite3.Row
            return conn
        for patcher in (patch.object(db, '_sqlite_conn', side_effect=connect),
                        patch.object(codex, 'SMS_PROVIDER', 'local')):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.http = Mock()

    def add(self, n=1):
        return pool.import_numbers('\n'.join(f'1500000{i:04}|https://example.com/sms?token=test-{i}' for i in range(n)))

    def test_import_delimiters_normalization_and_deduplication(self):
        result = pool.import_numbers('\ufeff15025243641|https://example.com/a?token=abc-def\n'
            '15025243683----https://example.com/b\n'
            '15025243701-https://example.com/c\n'
            '+8615025243701|https://example.com/unchanged\n\n')
        self.assertEqual((result['added'], result['duplicates'], result['errors']), (3, 1, []))
        item = pool.acquire()
        self.assertEqual(item[1], '8615025243641')
        self.assertEqual(pool.get_url(item[0]), 'https://example.com/a?token=abc-def')
        self.assertEqual(pool.list_numbers()['counts'], {'unused': 2, 'used': 1, 'error': 0})

    def test_invalid_lines_and_urls_are_reported_without_tokens(self):
        result = pool.import_numbers('bad-secret\n15000000000|file:///secret\n'
            '15000000001|https://user:password@example.com\n15000000002|https://[bad')
        self.assertEqual([e['line'] for e in result['errors']], [1, 2, 3, 4])
        self.assertNotIn('secret', str(result))
        for value in (None, [], 42, 'x' * (2 * 1024 * 1024 + 1)):
            with self.assertRaises(ValueError):
                pool.import_numbers(value)

    def test_atomic_allocation_across_connections(self):
        self.add(20)
        with ThreadPoolExecutor(max_workers=8) as executor:
            allocated = list(executor.map(lambda _: pool.acquire(), range(28)))
        numbers = [n for n in allocated if n]
        self.assertEqual(len(numbers), 20)
        self.assertEqual(len(set(numbers)), 20)
        self.assertEqual(pool.list_numbers('unused')['total'], 0)

    def test_fail_preserves_first_reason_and_never_recycles(self):
        self.add()
        activation, _ = sms.acquire_number(self.http)
        sms.record_failure(activation, '号码已被使用 https://example.com/?token=secret')
        sms.cancel(activation, self.http)
        result = pool.list_numbers('error')
        self.assertEqual(result['total'], 1)
        self.assertIn('号码已被使用', result['items'][0]['failure_reason'])
        self.assertNotIn('secret', str(result))
        self.assertNotIn('sms_url', result['items'][0])
        self.assertEqual(self.add()['duplicates'], 1)
        with self.assertRaises(sms.SmsNoNumbersError):
            sms.acquire_number(self.http)
        self.http.get.assert_not_called()

    def test_pagination_and_bad_filter(self):
        self.add(3)
        self.assertEqual(len(pool.list_numbers(limit=1, offset=1)['items']), 1)
        for args in [('bad', 1, 0), ('', 501, 0), ('', 0, 0), ('', 1, -1)]:
            with self.assertRaises(ValueError):
                pool.list_numbers(*args)

    def test_plain_and_json_codes(self):
        samples = ['您的验证码是 123456，5分钟有效', '123456',
            {'code': '123456'}, {'data': {'sms': '验证码 123456'}},
            {'code': 200, 'message': '123456'}, {'data': {'code': 123456}}]
        self.add()
        activation, _ = sms.acquire_number(self.http)
        for sample in samples:
            with self.subTest(sample=sample):
                self.http.get.return_value = Mock(status_code=200, text=json.dumps(sample) if not isinstance(sample, str) else sample)
                self.assertEqual(sms.wait_for_sms_code(activation, self.http, max_wait=1), '123456')
        self.assertFalse(self.http.get.call_args.kwargs['allow_redirects'])
        self.assertIn('timeout', self.http.get.call_args.kwargs)
        sms.complete(activation, self.http)
        self.assertEqual(pool.list_numbers('used')['total'], 1)

    def test_does_not_read_codes_from_unrelated_fields(self):
        for sample in ({'timestamp': 123456, 'phone': '15025243641'}, '15025243641', {'code': 200}, [], True):
            with self.subTest(sample=sample):
                self.assertEqual(sms._extract_local_code(sample), '')

    def test_timeout_excludes_old_code(self):
        self.add()
        activation, _ = sms.acquire_number(self.http)
        self.http.get.return_value = Mock(status_code=200, text='123456')
        with patch.object(codex, 'SMS_POLL_INTERVAL', 0.005):
            with self.assertRaises(sms.SmsCodeTimeout):
                sms.wait_for_sms_code(activation, self.http, max_wait=0.02, exclude_codes={'123456'})
        self.assertIn('超时', pool.list_numbers('error')['items'][0]['failure_reason'])

    def test_http_failures_persist_sanitized_reason(self):
        for error in (Mock(status_code=403, text='token=secret'), RuntimeError('https://secret-url'),
                      Mock(status_code=200, text='{"success":false,"message":"token=secret"}')):
            with self.subTest(error=error):
                pool.import_numbers(f'150{10000000 + pool.list_numbers()["total"]}|https://example.com/sms')
                activation, _ = sms.acquire_number(self.http)
                self.http.get.reset_mock(side_effect=True)
                if isinstance(error, Exception):
                    self.http.get.side_effect = error
                else:
                    self.http.get.return_value = error
                with self.assertRaises(sms.SmsProviderError) as caught:
                    sms.wait_for_sms_code(activation, self.http, max_wait=1)
                self.assertNotIn('secret', str(caught.exception))
                self.assertEqual(pool.list_numbers('error')['total'], pool.list_numbers()['total'])

    def test_local_id_survives_provider_switch(self):
        self.add()
        activation, _ = sms.acquire_number(self.http)
        with patch.object(codex, 'SMS_PROVIDER', 'grizzly'):
            sms.set_status(activation, 1, self.http)
            sms.cancel(activation, self.http)
        self.assertEqual(pool.list_numbers('error')['total'], 1)
        self.http.get.assert_not_called()

    def test_registration_failure_reaches_pool_with_actual_reason(self):
        from core import protocol_phone
        self.add()
        with patch.object(protocol_phone.settings, 'PROTOCOL_REGISTRATION_PHONE_ENABLED', True), \
             patch.object(sms, '_http', return_value=self.http), \
             patch.object(protocol_phone, '_post', side_effect=RuntimeError('号码已被使用')):
            with self.assertRaisesRegex(RuntimeError, '号码已被使用'):
                protocol_phone.verify_registration_phone(Mock())
        self.assertEqual(pool.list_numbers('error')['items'][0]['failure_reason'], '号码已被使用')
        self.http.close.assert_called_once()

    def test_oauth_send_and_validate_failures_reach_pool(self):
        from core import codex_oauth as oauth
        for phase in ('send', 'validate'):
            with self.subTest(phase=phase):
                pool.import_numbers(f'150{10000000 + pool.list_numbers()["total"]}|https://example.com/sms')
                rejected = Mock(status_code=400, text='invalid_phone_number')
                replies = [rejected] if phase == 'send' else [Mock(status_code=200, text='{}'), rejected]
                self.http.get.return_value = Mock(status_code=200, text='123456')
                with patch.object(sms, '_http', return_value=self.http), \
                     patch.object(codex, 'SMS_MAX_RETRIES', 1), \
                     patch.object(oauth, '_post_json', side_effect=replies), \
                     patch.object(oauth, '_sleep_before_phone_retry'):
                    with self.assertRaises(RuntimeError):
                        oauth._do_phone_verification(Mock())
                row = pool.list_numbers('error')['items'][0]
                self.assertIn('发送失败' if phase == 'send' else '验证失败', row['failure_reason'])
                self.assertIn('HTTP 400', row['failure_reason'])

    def test_registration_success_uses_imported_url_and_retains_used_state(self):
        from core import protocol_phone
        self.add()
        sent = {'page': {'type': 'phone_otp_verification'}, 'continue_url': '/phone-verification'}
        finished = {'page': {'type': 'external_url'}, 'continue_url': 'https://auth.openai.com/authorize/continue'}
        self.http.get.return_value = Mock(status_code=200, text='123456')
        with patch.object(protocol_phone.settings, 'PROTOCOL_REGISTRATION_PHONE_ENABLED', True), \
             patch.object(sms, '_http', return_value=self.http), \
             patch.object(protocol_phone, '_post', side_effect=[sent, finished]) as post:
            self.assertEqual(protocol_phone.verify_registration_phone(Mock()), finished)
        self.assertEqual(post.call_args_list[0].args[2]['phone_number'], '+8615000000000')
        self.assertEqual(self.http.get.call_args.args[0], 'https://example.com/sms?token=test-0')
        self.assertEqual(pool.list_numbers('used')['total'], 1)

    def test_export_covers_entire_filter_and_round_trips(self):
        self.add(125)
        activation, _ = pool.acquire()
        pool.fail(activation, '号码被拒绝')
        used, _ = pool.acquire()
        self.assertEqual(len(''.join(pool.export_numbers()).splitlines()), 125)
        self.assertEqual(len(''.join(pool.export_numbers('unused')).splitlines()), 123)
        self.assertEqual(len(''.join(pool.export_numbers('error')).splitlines()), 1)
        self.assertEqual(''.join(pool.export_numbers('used')), '8615000000001|https://example.com/sms?token=test-1\n')
        self.assertEqual(pool.import_numbers(''.join(pool.export_numbers()))['duplicates'], 125)
        with self.assertRaises(ValueError):
            pool.export_numbers('invalid')

    def test_delete_only_selected_and_clear_preserve_id_watermark(self):
        self.add(3)
        first, _ = pool.acquire()
        ids = [item['id'] for item in pool.list_numbers()['items']]
        self.assertEqual(pool.delete_numbers([ids[0], ids[0], 999999]), 1)
        self.assertEqual(pool.list_numbers()['total'], 2)
        self.assertEqual(pool.delete_numbers(clear=True), 2)
        self.assertEqual(pool.list_numbers()['total'], 0)
        self.assertEqual(pool.delete_numbers(clear=True), 0)
        self.add()
        new, _ = pool.acquire()
        self.assertGreater(int(new.split(':')[1]), max(ids))
        with self.assertRaises(ValueError):
            pool.get_url(first)
        pool.fail(first, '迟到的旧任务失败')
        self.assertEqual(pool.list_numbers('used')['total'], 1)
        self.assertEqual(pool.list_numbers('error')['total'], 0)

    def test_invalid_delete_never_modifies_pool(self):
        self.add(2)
        for ids in (None, [], '1', [True], [0], [-1], ['1'], [2**63], [1]*501):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                pool.delete_numbers(ids)
        self.assertEqual(pool.list_numbers()['total'], 2)

    def test_export_delete_clear_routes_require_auth_and_confirmation(self):
        with patch('core.account_inspection_service.app_startup_recovery_guard', side_effect=lambda: nullcontext(False)):
            client = create_app(auth_code='test-auth').test_client()
        self.add(2)
        for method, url in [('get','/api/sms/local/export'), ('post','/api/sms/local/delete'), ('post','/api/sms/local/clear')]:
            self.assertEqual(getattr(client, method)(url).status_code, 401)
        client.environ_base['HTTP_X_AUTH_CODE'] = 'test-auth'
        exported = client.get('/api/sms/local/export?status=unused')
        self.assertEqual(exported.status_code, 200)
        self.assertTrue(exported.is_streamed)
        self.assertEqual(client.head('/api/sms/local/export?status=unused').data, b'')
        self.assertIn('attachment;', exported.headers['Content-Disposition'])
        self.assertIn('sms-pool-unused.txt', exported.headers['Content-Disposition'])
        self.assertEqual(exported.headers['Cache-Control'], 'no-store')
        self.assertEqual(len(exported.text.splitlines()), 2)
        self.assertIn('|https://example.com/sms?token=test-0', exported.text)
        self.assertEqual(client.get('/api/sms/local/export?status=invalid').status_code, 400)
        ids = [pool.list_numbers()['items'][0]['id']]
        self.assertEqual(client.post('/api/sms/local/delete', json={'ids':ids}).status_code, 400)
        self.assertEqual(client.post('/api/sms/local/delete', json={'ids':[True],'confirm':True}).status_code, 400)
        self.assertEqual(client.post('/api/sms/local/delete', json={'ids':ids,'confirm':True}).json['deleted'], 1)
        self.assertEqual(client.post('/api/sms/local/clear', json={'confirm':True}).status_code, 400)
        self.assertEqual(pool.list_numbers()['total'], 1)
        self.assertEqual(client.post('/api/sms/local/clear', json={'confirm':'清空号池'}).json['deleted'], 1)
        self.assertEqual(client.get('/api/sms/local/pool').json['total'], 0)
        self.assertEqual(client.get('/api/sms/local/export').text, '')

    def test_transient_network_error_retries_same_number(self):
        self.add()
        activation, _ = pool.acquire()
        self.http.get.side_effect = [TimeoutError('secret-url'), Mock(status_code=200, text='123456')]
        with patch('core.task_control.sleep') as sleep:
            self.assertEqual(sms.wait_for_sms_code(activation, self.http, max_wait=10), '123456')
        self.assertEqual(self.http.get.call_count, 2)
        sleep.assert_called_once_with(1)
        self.assertEqual(pool.list_numbers('error')['total'], 0)

    def test_transient_statuses_retry_but_authentication_error_does_not(self):
        self.add(4)
        for status in (408, 429, 503):
            activation, _ = pool.acquire()
            self.http.get.side_effect = [Mock(status_code=status), Mock(status_code=200, text='123456')]
            with patch('core.task_control.sleep'):
                self.assertEqual(sms.wait_for_sms_code(activation, self.http, max_wait=10), '123456')
        self.http.get.reset_mock(side_effect=True)
        self.http.get.return_value = Mock(status_code=401, text='token=secret')
        activation, _ = pool.acquire()
        with self.assertRaisesRegex(sms.SmsProviderError, 'HTTP 401'):
            sms.wait_for_sms_code(activation, self.http, max_wait=10)
        self.http.get.assert_called_once()

    def test_transient_retry_limit_and_sanitized_final_reason(self):
        self.add()
        activation, _ = pool.acquire()
        self.http.get.side_effect = TimeoutError('https://example.com/?token=secret')
        with patch('core.task_control.sleep') as sleep, self.assertRaises(sms.SmsProviderError):
            sms.wait_for_sms_code(activation, self.http, max_wait=10)
        self.assertEqual(self.http.get.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2])
        self.assertEqual(pool.list_numbers('error')['total'], 1)
        self.assertNotIn('secret', pool.list_numbers('error')['items'][0]['failure_reason'])

    def test_request_timeout_is_capped_and_late_code_is_rejected(self):
        self.add()
        activation, _ = pool.acquire()
        def slow(*args, **kwargs):
            time.sleep(0.04)
            return Mock(status_code=200, text='123456')
        self.http.get.side_effect = slow
        with self.assertRaises(sms.SmsCodeTimeout):
            sms.wait_for_sms_code(activation, self.http, max_wait=0.02)
        self.assertGreater(self.http.get.call_args.kwargs['timeout'], 0)
        self.assertLessEqual(self.http.get.call_args.kwargs['timeout'], 0.02)
        self.assertEqual(pool.list_numbers('error')['total'], 1)

    def test_submillisecond_budget_never_becomes_unlimited_curl_timeout(self):
        with patch.object(pool, 'get_url', return_value='https://example.com/sms'), \
             patch.object(sms.time, 'monotonic', return_value=0):
            with self.assertRaises(sms.SmsCodeTimeout):
                sms._fetch_local_code('local:1', self.http, deadline=0.0005)
        self.http.get.assert_not_called()

    def test_retry_does_not_sleep_beyond_remaining_budget(self):
        self.add()
        activation, _ = pool.acquire()
        self.http.get.side_effect = TimeoutError('transient')
        started = time.monotonic()
        with self.assertRaises(sms.SmsCodeTimeout):
            sms.wait_for_sms_code(activation, self.http, max_wait=0.02)
        self.assertLess(time.monotonic() - started, 0.5)
        self.http.get.assert_called_once()

    def test_streaming_export_is_lazy_batched_and_closable(self):
        self.add(600)
        active = []
        def connect():
            connection = sqlite3.connect(self.path)
            connection.row_factory = sqlite3.Row
            active.append(connection)
            return connection
        with patch.object(db, '_sqlite_conn', side_effect=connect):
            stream = pool.export_numbers()
            self.assertEqual(active, [])
            first = next(stream)
            self.assertEqual(len(first.splitlines()), 256)
            self.assertEqual(len(active), 1)
            stream.close()
            with self.assertRaises(sqlite3.ProgrammingError):
                active[0].execute('SELECT 1')
        self.assertEqual(len(''.join(pool.export_numbers()).splitlines()), 600)

    def test_status_index_is_created_for_existing_pool(self):
        self.add()
        with sqlite3.connect(self.path) as connection:
            query = "SELECT id,phone FROM local_sms_pool WHERE status='unused' ORDER BY id LIMIT 1"
            plan = ' '.join(str(row) for row in connection.execute('EXPLAIN QUERY PLAN ' + query))
        self.assertIn('local_sms_pool_status_id', plan)
        self.assertIn('SEARCH', plan)

    def test_routes_and_both_config_pages(self):
        with patch('core.account_inspection_service.app_startup_recovery_guard', side_effect=lambda: nullcontext(False)):
            client = create_app(auth_code='test-auth').test_client()
        self.assertEqual(client.get('/api/sms/local/pool').status_code, 401)
        client.environ_base['HTTP_X_AUTH_CODE'] = 'test-auth'
        response = client.post('/api/sms/local/import', json={'text': '15000000001|https://example.com/sms'})
        self.assertEqual(response.json['added'], 1)
        self.assertEqual(client.get('/api/sms/local/pool?status=unused').json['total'], 1)
        self.assertEqual(client.get('/api/sms/local/pool?status=bad').status_code, 400)
        self.assertEqual(client.get('/api/sms/local/pool?limit=no').status_code, 400)
        self.assertEqual(client.post('/api/sms/local/import', json=[]).status_code, 400)
        self.assertEqual(client.post('/api/sms/local/import', json={'text': []}).status_code, 400)
        for path in ('/?ui=modern', '/?ui=legacy'):
            page = client.get(path)
            self.assertEqual(page.status_code, 200)
            self.assertIn(b'href="/sms-pool"', page.data)
            self.assertNotIn(b'function renderLocalSmsPoolTools()', page.data)
            self.assertNotIn(b'id="localSmsImportText"', page.data)
        page = client.get('/sms-pool')
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers['Cache-Control'], 'no-store')
        self.assertIn('本地短信接码号池'.encode(), page.data)
        self.assertIn(b'function renderLocalSmsPoolTools()', page.data)
        self.assertIn(b"document.getElementById('localSmsPoolManager').innerHTML = renderLocalSmsPoolTools();", page.data)
        self.assertIn(b'loadLocalSmsPool(0);', page.data)
        self.assertNotIn(b'MutationObserver', page.data)
        anonymous = client.application.test_client()
        denied = anonymous.get('/sms-pool')
        self.assertEqual(denied.status_code, 302)
        self.assertIn('/login?next=/sms-pool', denied.headers['Location'])
        signed_in = anonymous.post('/login', data={'auth_code': 'test-auth', 'next': '/sms-pool'})
        self.assertEqual(signed_in.status_code, 302)
        self.assertEqual(anonymous.get('/sms-pool').status_code, 200)
        self.assertEqual(anonymous.get('/api/sms/local/pool').status_code, 200)
        fields = {f['key']: f for f in config_editor.EDITABLE_FIELDS}
        self.assertIn({'value': 'local', 'label': '本地号码池'}, fields['SMS_PROVIDER']['choices'])


if __name__ == '__main__':
    unittest.main()
