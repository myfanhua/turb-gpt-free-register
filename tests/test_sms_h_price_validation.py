"""H 价格与接口 ASCII/32 字符契约对齐；假 HTTP，禁止真实取号。"""
import json
import unittest
from contextlib import ExitStack
from unittest.mock import patch
from config import codex as cfg
from core import sms_provider as sms
from tests import test_sms_provider_h as fixture


class HPriceValidationTests(unittest.TestCase):
    def setUp(self):
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.multiple(cfg,SMS_PROVIDER='h',H_API_BASE='http://localhost:8788',
            H_ADMIN_AUTH_CODE='fake',SMS_SERVICE='12345',SMS_COUNTRY='',SMS_MAX_PRICE='',H_PHONE_PREFIX=''))

    def take(self,price,mode='new'):
        http=fixture._Http([{'item':{'id':'fake-h-id','phone':'447700900123'}}])
        with patch.object(cfg,'SMS_MAX_PRICE',price),patch.object(cfg,'H_PHONE_ACQUIRE_MODE',mode):
            sms.acquire_number(http)
        return json.loads(http.calls[0]['data'])

    def test_server_rejected_prices_never_reach_take_request(self):
        invalid=['0_5','٠.٥','０.５','+0.5','9'*33,'1e99','1e-31','1e32','0'*33,'0e+'+'9'*30]
        for mode in ('new','reusable'):
            for price in invalid:
                with self.subTest(mode=mode,price=price),patch.object(cfg,'H_PHONE_ACQUIRE_MODE',mode),patch.object(cfg,'SMS_MAX_PRICE',price):
                    http=fixture._Http([{'item':{'id':'fake-h-id','phone':'447700900123'}}])
                    with self.assertRaises(sms.SmsProviderError):sms.acquire_number(http)
                    self.assertEqual(http.calls,[])

    def test_supported_decimal_exponent_and_precision_are_forwarded_without_rounding(self):
        for price in ('.5','1e-3','1.','0.5000','1e-7','1e-30','1e31','0.12345678901234567890'):
            with self.subTest(price=price):
                self.assertEqual(self.take(price)['maxPrice'],price)

    def test_zero_blank_and_zero_with_large_exponent_are_unlimited(self):
        for price in ('',None,'0','000.000','0e999999999999999999999999999','0e+'+'9'*29):
            with self.subTest(price=price):self.assertNotIn('maxPrice',self.take(price))
