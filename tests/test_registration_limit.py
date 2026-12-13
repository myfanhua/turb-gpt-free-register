"""批量注册 500 数量边界；临时库、假调度器，不执行真实注册。"""
import re
import unittest
from pathlib import Path
from unittest.mock import MagicMock,patch
from config import email as cfg, register as reg_cfg
from core import db,registration_service as svc
from tests import test_registration_jobs_performance as storage
from webui.app import create_app


class RegistrationLimitTests(unittest.TestCase):
    def setUp(self):
        storage.RegistrationJobsPerformanceTests.setUp(self)
        self.client=create_app(auth_code='audit').test_client()
        self.client.environ_base.update(HTTP_X_AUTH_CODE='audit',HTTP_ACCEPT_ENCODING='identity')
        self.stack.enter_context(patch.multiple(cfg,USE_EMAIL_SERVICE=True,EMAIL_SOURCE='generic_api'))
        self.stack.enter_context(patch.object(db,'generic_api_email_pool_summary',return_value={'available':1000}))
        self.submit=self.stack.enter_context(patch.object(svc,'submit_registration',side_effect=lambda count,workers:[{'id':i} for i in range(1,count+1)]))

    def test_accepts_201_to_500_and_keeps_worker_clamp(self):
        for count in (1,200,201,500):
            result=self.client.post('/api/jobs',json={'count':count,'workers':99})
            self.assertEqual(result.status_code,200)
            self.assertEqual(result.json['submitted'],count)
            self.submit.assert_called_with(count=count,workers=16)

    def test_rejects_out_of_bounds_before_submission(self):
        for count in (0,-1,501):
            result=self.client.post('/api/jobs',json={'count':count})
            self.assertEqual(result.status_code,400)
            self.assertIn('1~500',result.json['error'])
        self.submit.assert_not_called()

    def test_manual_otp_mode_still_rejects_multiple_jobs(self):
        with patch.object(cfg,'USE_EMAIL_SERVICE',False),patch.object(reg_cfg,'REGISTER_EMAIL','test@example.test'):
            result=self.client.post('/api/jobs',json={'count':500})
        self.assertEqual(result.status_code,400)
        self.submit.assert_not_called()

    def test_modern_and_legacy_count_inputs_allow_500(self):
        root=Path(__file__).resolve().parents[1]
        for filename,field in [('index.html','regCountV2'),('index_legacy.html','regCount')]:
            html=(root/'webui/templates'/filename).read_text()
            tag=re.search(r'<input[^>]*id="'+field+r'"[^>]*>',html).group()
            self.assertIn('max="500"',tag)
            self.assertIn('min="1"',tag)

    def test_service_enqueues_500_without_launching_any_worker(self):
        executor=MagicMock()
        with patch.object(svc,'get_executor',return_value=executor),patch.object(svc,'get_executor_workers',return_value=3):
            jobs=REAL_SUBMIT(count=500,email_source='generic_api',workers=3)
        self.assertEqual(len(jobs),500)
        self.assertEqual(executor.submit.call_count,500)
        self.assertEqual(len({j['id'] for j in jobs}),500)
        self.assertTrue(all(j['status']=='pending' for j in jobs))


REAL_SUBMIT=svc.submit_registration
