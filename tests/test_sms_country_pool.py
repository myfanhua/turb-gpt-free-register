"""多国家随机取号：只模拟供应商调用，不请求真实号码或写运行配置。"""
import json
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, patch

from config import codex
from core import sms_provider as sms
from webui import config_editor


class SmsCountryPoolTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.multiple(codex, SMS_COUNTRY='6,10', SMS_SERVICE='dr',
            SMS_MAX_PRICE='', SMSBOWER_USE_V2=True, SMSBOWER_PROVIDER_IDS='',
            SMSBOWER_EXCEPT_PROVIDER_IDS='', L_PHONE_PREFIX='', H_PHONE_PREFIX='', H_PHONE_ACQUIRE_MODE='new'))
        self.stack.enter_context(patch.dict(sms._ACQUIRED_AT, {}, clear=True))
        self.http = Mock()

    def request(self, provider):
        self.stack.enter_context(patch.object(codex, 'SMS_PROVIDER', provider))
        if provider == 'grizzly':
            return self.stack.enter_context(patch.object(sms, '_request_grizzly', return_value='ACCESS_NUMBER:id:447700900123'))
        if provider == 'tiger':
            return self.stack.enter_context(patch.object(sms, '_request_tiger', return_value={'activationId':'id','phoneNumber':'447700900123'}))
        if provider == 'smsbower':
            return self.stack.enter_context(patch.object(sms, '_request_smsbower_number', side_effect=lambda http, params: (
                params, json.dumps({'activationId':'id','phoneNumber':'447700900123'}))))
        return self.stack.enter_context(patch.object(sms, '_post_' + provider + '_json', return_value={'item':{'id':'id','phone':'447700900123'}}))

    def country_sent(self, provider, call):
        return call.args[2 if provider in ('l','h') else 1]['country']

    def test_every_provider_selects_once_per_acquisition(self):
        for provider in ('grizzly','smsbower','tiger','l','h'):
            with self.subTest(provider=provider), patch.object(sms.random, 'choice', side_effect=['6','10']) as choose:
                request = self.request(provider)
                self.assertEqual(sms.acquire_number(self.http), ('id','447700900123'))
                self.assertEqual(sms.acquire_number(self.http), ('id','447700900123'))
                self.assertEqual([self.country_sent(provider,c) for c in request.call_args_list], ['6','10'])
                self.assertEqual(choose.call_count, 2)
                self.assertEqual(choose.call_args.args[0], ['6','10'])
                self.http.get.assert_not_called()
                self.http.post.assert_not_called()

    def test_explicit_country_list_overrides_saved_list(self):
        request = self.request('grizzly')
        with patch.object(sms.random, 'choice', return_value='19') as choose:
            sms.acquire_number(self.http, country=' 0, 19 ')
        choose.assert_called_once_with(['0','19'])
        self.assertEqual(self.country_sent('grizzly',request.call_args), '19')

    def test_trim_empty_segments_deduplicate_and_support_chinese_comma(self):
        request = self.request('grizzly')
        with patch.object(codex, 'SMS_COUNTRY', ' 0, ,10，10, '), patch.object(sms.random, 'choice', return_value='0') as choose:
            sms.acquire_number(self.http)
        choose.assert_called_once_with(['0','10'])
        self.assertEqual(self.country_sent('grizzly',request.call_args), '0')

    def test_single_country_does_not_randomize(self):
        request = self.request('grizzly')
        for value in ('0', ' 6 ', '6,6'):
            with self.subTest(value=value), patch.object(codex, 'SMS_COUNTRY', value), patch.object(sms.random, 'choice') as choose:
                sms.acquire_number(self.http)
                choose.assert_not_called()
                self.assertEqual(self.country_sent('grizzly',request.call_args), '0' if value=='0' else '6')

    def test_h_explicit_empty_keeps_unrestricted_even_with_saved_list(self):
        request = self.request('h')
        with patch.object(codex, 'H_PHONE_PREFIX', '1'), patch.object(sms.random, 'choice') as choose:
            self.assertEqual(sms.acquire_number(self.http, country='')[1], '447700900123')
        choose.assert_not_called()
        self.assertEqual(self.country_sent('h',request.call_args), '')

    def test_non_h_explicit_empty_keeps_original_fallback_to_saved_value(self):
        request = self.request('grizzly')
        with patch.object(sms.random, 'choice', return_value='10'):
            sms.acquire_number(self.http, country='')
        self.assertEqual(self.country_sent('grizzly',request.call_args), '10')

    def test_blank_config_stays_blank(self):
        request = self.request('h')
        with patch.object(codex, 'SMS_COUNTRY', ''), patch.object(sms.random, 'choice') as choose:
            sms.acquire_number(self.http)
        choose.assert_not_called()
        self.assertEqual(self.country_sent('h',request.call_args), '')

    def test_comma_only_list_fails_before_provider_request(self):
        request = self.request('grizzly')
        for value in (',', ' ，,  ， '):
            with self.subTest(value=value), patch.object(codex, 'SMS_COUNTRY', value):
                with self.assertRaisesRegex(sms.SmsProviderError, '国家代码'):
                    sms.acquire_number(self.http)
        request.assert_not_called()

    def test_smsbower_compatibility_fallback_keeps_the_selected_country(self):
        self.stack.enter_context(patch.object(codex, 'SMS_PROVIDER', 'smsbower'))
        with patch.object(sms.random, 'choice', return_value='10') as choose, \
             patch.object(sms, '_request_smsbower', side_effect=[sms.SmsNoNumbersError('NO_NUMBERS'), 'ACCESS_NUMBER:id:447700900123']) as request:
            sms.acquire_number(self.http)
        choose.assert_called_once()
        self.assertEqual([call.args[1]['country'] for call in request.call_args_list], ['10','10'])

    def test_multiple_countries_with_fixed_l_h_prefix_fail_before_purchase(self):
        for provider in ('l','h'):
            with self.subTest(provider=provider), patch.object(codex, provider.upper()+'_PHONE_PREFIX', '1'):
                request = self.request(provider)
                with self.assertRaisesRegex(sms.SmsProviderError, 'PHONE_PREFIX'):
                    sms.acquire_number(self.http)
                request.assert_not_called()

    def test_local_pool_ignores_country_configuration(self):
        self.stack.enter_context(patch.object(codex, 'SMS_PROVIDER', 'local'))
        with patch('core.local_sms_pool.acquire', return_value=('local:1','8615000000001')), \
             patch.object(codex, 'SMS_COUNTRY', ',,,'), patch.object(sms.random, 'choice') as choose:
            self.assertEqual(sms.acquire_number(self.http), ('local:1','8615000000001'))
        choose.assert_not_called()

    def test_config_help_and_serialization_accept_list_without_writing_config(self):
        field = next(f for f in config_editor.EDITABLE_FIELDS if f['key']=='SMS_COUNTRY')
        self.assertIn('逗号', field['help'])
        self.assertIn('随机', field['help'])
        self.assertIn('6,10', config_editor._format_env_value('6,10', 'str'))


if __name__ == '__main__':
    unittest.main()
