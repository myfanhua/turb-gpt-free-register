"""H 国家不限和限价：假 HTTP，不取真实号码、不产生费用。"""
import json
import os
import unittest
from contextlib import ExitStack
from unittest.mock import patch
from config import codex as cfg, env_loader
from core import sms_provider as sms
from tests import test_sms_provider_h as fixture
from webui import config_editor


class HCountryPriceTests(unittest.TestCase):
    def setUp(self):
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.multiple(cfg,SMS_PROVIDER='h',H_API_BASE='http://localhost:8788',
            H_ADMIN_AUTH_CODE='fake',SMS_SERVICE='12345',SMS_COUNTRY='',SMS_MAX_PRICE='0.50',
            H_PHONE_PREFIX='',H_PHONE_ACQUIRE_MODE='new'))

    def http(self):
        return fixture._Http([{'item':{'id':'test-h-id','phone':'+447700900123'}}])

    def test_unrestricted_country_and_cap_sent_in_both_acquire_modes(self):
        for mode,path in [('new','take-phone'),('reusable','take-reusable-phone')]:
            http=self.http()
            with patch.object(cfg,'H_PHONE_ACQUIRE_MODE',mode):
                self.assertEqual(sms.acquire_number(http),('test-h-id','447700900123'))
            self.assertTrue(http.calls[0]['url'].endswith('/'+path))
            self.assertEqual(json.loads(http.calls[0]['data']),dict(projectId='12345',country='',maxPrice='0.50'))
            self.assertFalse(http.closed)

    def test_explicit_empty_country_does_not_fall_back_to_configured_country(self):
        http=self.http()
        with patch.object(cfg,'SMS_COUNTRY','us'):
            sms.acquire_number(http,country='')
        self.assertEqual(json.loads(http.calls[0]['data'])['country'],'')

    def test_random_country_ignores_fixed_prefix(self):
        http=self.http()
        with patch.object(cfg,'H_PHONE_PREFIX','1'):
            self.assertEqual(sms.acquire_number(http)[1],'447700900123')

    def test_empty_and_zero_prices_are_unlimited(self):
        for value in ('','  ',None,'0','0.00',0):
            with self.subTest(value=value),patch.object(cfg,'SMS_COUNTRY','us'),patch.object(cfg,'SMS_MAX_PRICE',value):
                http=self.http();sms.acquire_number(http)
                self.assertNotIn('maxPrice',json.loads(http.calls[0]['data']))

    def test_invalid_price_never_causes_unlimited_paid_request(self):
        for value in ('-1','NaN','Infinity','-Infinity','bad',True):
            with self.subTest(value=value),patch.object(cfg,'SMS_COUNTRY','us'),patch.object(cfg,'SMS_MAX_PRICE',value):
                http=self.http()
                with self.assertRaises(sms.SmsProviderError):sms.acquire_number(http)
                self.assertEqual(http.calls,[])

    def test_fixed_country_prefix_compatibility_and_decimal_precision(self):
        http=fixture._Http([{'item':{'id':'h-fixed','phone':'2025550123'}}])
        with patch.object(cfg,'SMS_COUNTRY','us'),patch.object(cfg,'H_PHONE_PREFIX','1'),patch.object(cfg,'SMS_MAX_PRICE',' 0.12345678901234567890 '):
            self.assertEqual(sms.acquire_number(http)[1],'12025550123')
        self.assertEqual(json.loads(http.calls[0]['data'])['maxPrice'],'0.12345678901234567890')

    def test_editor_describes_country_and_price_semantics(self):
        fields={f['key']:f for f in config_editor.EDITABLE_FIELDS}
        self.assertIn('H',fields['SMS_COUNTRY']['help'])
        self.assertIn('留空不限',fields['SMS_COUNTRY']['help'])
        self.assertIn('元',fields['SMS_MAX_PRICE']['help'])
        self.assertIn('0',fields['SMS_MAX_PRICE']['help'])

    def test_saved_blank_country_survives_env_reload_without_changing_other_defaults(self):
        namespace={'SMS_COUNTRY':'10','OTHER_LABEL':'fallback'}
        with patch.object(env_loader,'ensure_loaded'),patch.dict(os.environ,{'SMS_COUNTRY':'','OTHER_LABEL':''}):
            env_loader.apply_env_overrides(namespace,{'SMS_COUNTRY':'str','OTHER_LABEL':'str'})
        self.assertEqual(namespace['SMS_COUNTRY'],'')
        self.assertEqual(namespace['OTHER_LABEL'],'fallback')
        self.assertEqual(config_editor._format_env_value('', 'str', fallback='10'),'')

    def test_editor_reads_saved_blank_country_as_unrestricted(self):
        field=next(f for f in config_editor.EDITABLE_FIELDS if f['key']=='SMS_COUNTRY')
        for file_values in ({'SMS_COUNTRY':''},{}):
            with self.subTest(file_values=file_values),patch.object(config_editor,'EDITABLE_FIELDS',[field]), \
                 patch('config.env_loader.load_env'),patch('config.env_loader.read_env_file',return_value=file_values), \
                 patch.dict(os.environ,{'SMS_COUNTRY':''}):
                self.assertEqual(config_editor.get_config()[0]['value'],'')
