"""第二轮全仓审计：启动恢复、导入原子性、日志边界和压缩协商。"""
import gzip
import io
import json
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch
from core import db,registration_service
from tests import test_codex_retry_performance as storage
from webui.app import create_app,_read_log_tail


class DeepAuditTests(unittest.TestCase):
    def setUp(self):
        storage.CodexRetryPerformanceTests.setUp(self)
        self.stack.enter_context(patch('webui.app.svc.submit_registration',return_value=[]))

    def client(self):
        client=create_app(auth_code='audit').test_client()
        client.environ_base.update(HTTP_X_AUTH_CODE='audit',HTTP_ACCEPT_ENCODING='identity')
        return client

    def test_recovery_updates_only_active_rows_and_revokes_generation(self):
        methods=[('codex_agent',db.recover_interrupted_codex_agents),('plan_check',db.recover_interrupted_plan_checks),
                 ('extract_link',db.recover_interrupted_extract_links),('email_change',db.recover_interrupted_email_changes),
                 ('totp_setup',db.recover_interrupted_totp_setups),('live_check',db.recover_interrupted_live_checks)]
        before=db.get_account(100)
        for prefix,_ in methods:
            with db._LOCK,db._account_for_update(1) as row:
                row[prefix+'_status']='running';row[prefix+'_run_id']='old-generation'
        with patch.object(db,'_load_accounts',side_effect=AssertionError('full table read')),patch.object(db,'_save_accounts',side_effect=AssertionError('full rewrite')):
            for prefix,recover in methods:
                self.assertEqual(recover(),1)
                self.assertEqual(recover(),0)
                row=db.get_account(1)
                self.assertEqual(row[prefix+'_status'],'failed')
                self.assertIs(row[prefix+'_ok'],False)
                self.assertIsNone(row.get(prefix+'_run_id'))
        self.assertEqual(db.get_account(100),before)

    def test_repeated_app_factory_does_not_interrupt_own_queued_work(self):
        self.client()
        self.assertTrue(db.claim_account_totp_setup(1,run_id='current'))
        self.assertTrue(db.claim_account_codex_agent(2,run_id='current'))
        self.client()
        self.assertEqual(db.get_account(1)['totp_setup_status'],'queued')
        self.assertEqual(db.get_account(2)['codex_agent_status'],'queued')

    def test_import_registered_rolls_back_pool_if_account_insert_fails(self):
        db._save_generic_api_emails([{'id':1,'email':'new@example.test','status':'available','code_url':'https://fixture.invalid/old'}])
        with db.closing(db._sqlite_conn()) as conn,conn:
            conn.execute("CREATE TRIGGER fail_account_insert BEFORE INSERT ON accounts BEGIN SELECT RAISE(ABORT,'disk full'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            db.import_registered_email_accounts([{'email':'new@example.test','code_url':'https://fixture.invalid/new'}],source='generic_api')
        row=db.get_generic_api_email_by_email('new@example.test')
        self.assertEqual((row['status'],row['code_url']),('available','https://fixture.invalid/old'))
        self.assertIsNone(db.get_account_by_email('new@example.test'))

    def test_material_imports_do_not_load_or_rewrite_entire_pools(self):
        with patch.object(db,'_load_outlook',side_effect=AssertionError('full pool read')),patch.object(db,'_load_generic_api_emails',side_effect=AssertionError('full pool read')), \
             patch.object(db,'_load_imap_emails',side_effect=AssertionError('full pool read')):
            self.assertEqual(db.import_outlook_accounts([{'email':'out@example.test','password':'p','client_id':'c','refresh_token':'r'}]),(1,0))
            self.assertEqual(db.import_generic_api_emails([{'email':'api@example.test','code_url':'https://fixture.invalid/code'}]),(1,0))
            self.assertEqual(db.import_imap_emails([{'email':'imap@example.test','password':'p','server':'imap.example.test'}]),(1,0))
            self.assertEqual(db.import_generic_api_emails([{'email':'API@example.test','code_url':'https://fixture.invalid/other'}]),(0,1))

    def test_registered_import_uses_only_selected_source_and_rows(self):
        with patch.object(db,'_load_accounts',side_effect=AssertionError('full account read')),patch.object(db,'_load_outlook',side_effect=AssertionError('unrelated pool read')), \
             patch.object(db,'_load_generic_api_emails',side_effect=AssertionError('full pool read')),patch.object(db,'_load_imap_emails',side_effect=AssertionError('unrelated pool read')):
            self.assertEqual(db.import_registered_email_accounts([{'email':'new@example.test','code_url':'https://fixture.invalid/code'}],source='generic_api'),(1,0))
        self.assertEqual(db.count_accounts(),101)

    def test_log_missing_still_reports_current_running_state(self):
        result=_read_log_tail(self.root/'missing.log',max_bytes=64,running_fn=lambda:True)
        self.assertTrue(result['running'])
        self.assertEqual(result['log'],'')

    def test_log_read_is_bounded_if_file_grows_after_stat(self):
        class GrowingPath:
            def exists(self):return True
            def stat(self):return type('Stat',(),{'st_size':8})()
            def open(self,mode):return io.BytesIO(b'x'*10000)
        self.assertLessEqual(len(_read_log_tail(GrowingPath(),max_bytes=32)['log']),32)

    def test_log_rotation_between_exists_and_open_is_not_500(self):
        class Rotated:
            def exists(self):return True
            def stat(self):raise FileNotFoundError('rotated')
            def open(self,mode):raise FileNotFoundError('rotated')
        self.assertEqual(_read_log_tail(Rotated(),max_bytes=32)['log'],'')

    def test_gzip_quality_zero_is_respected_and_vary_always_set(self):
        client=self.client()
        response=client.get('/api/accounts?paged=1&limit=50',headers={'Accept-Encoding':'gzip;q=0, identity;q=1'})
        self.assertEqual(response.status_code,200)
        self.assertNotEqual(response.headers.get('Content-Encoding'),'gzip')
        self.assertIn('Accept-Encoding',response.headers.get('Vary',''))
        zipped=client.get('/api/accounts?paged=1&limit=50',headers={'Accept-Encoding':'gzip'})
        self.assertEqual(zipped.headers.get('Content-Encoding'),'gzip')
        self.assertEqual(json.loads(gzip.decompress(zipped.data))['total'],100)

    def prepared_download_fixture(self):
        app=create_app(auth_code='audit')
        client=app.test_client();client.environ_base.update(HTTP_X_AUTH_CODE='audit')
        for view in app.view_functions.values():
            for name,cell in zip(view.__code__.co_freevars,view.__closure__ or ()):
                if name=='_put_prepared_download':return client,cell.cell_contents
        self.fail('prepared download closure not found')

    def test_expired_prepared_download_is_rejected_without_new_upload(self):
        client,put=self.prepared_download_fixture()
        # Mock both clocks so this regression applies to parent and candidate.
        with patch('webui.app.time.time',return_value=100),patch('webui.app.time.monotonic',return_value=100):
            download_id=put(b'fixture','fixture.zip')
        with patch('webui.app.time.time',return_value=701),patch('webui.app.time.monotonic',return_value=701):
            self.assertEqual(client.get('/api/downloads/'+download_id).status_code,404)

    def test_head_does_not_consume_one_time_download(self):
        client,put=self.prepared_download_fixture()
        download_id=put(b'fixture','fixture.zip')
        self.assertEqual(client.head('/api/downloads/'+download_id).status_code,200)
        self.assertEqual(client.get('/api/downloads/'+download_id).data,b'fixture')
        self.assertEqual(client.get('/api/downloads/'+download_id).status_code,404)

    def test_prepared_cache_has_count_and_byte_bounds(self):
        client,put=self.prepared_download_fixture()
        with patch('webui.app._PREPARED_DOWNLOAD_MAX_BYTES',64,create=True),patch('webui.app._PREPARED_DOWNLOAD_MAX_ITEMS',2,create=True):
            one=put(b'1'*32,'one.zip');two=put(b'2'*32,'two.zip');three=put(b'3'*32,'three.zip')
            self.assertEqual(client.get('/api/downloads/'+one).status_code,404)
            self.assertEqual(client.get('/api/downloads/'+two).status_code,200)
            self.assertEqual(client.get('/api/downloads/'+three).status_code,200)
            with self.assertRaises(ValueError):put(b'0'*65,'large.zip')

    def test_startup_failure_is_not_cached_as_completed(self):
        with patch.object(db,'recover_interrupted_plan_checks',side_effect=[OSError('temporary recovery failure'),0]) as recover:
            with self.assertRaises(OSError):create_app(auth_code='audit')
            create_app(auth_code='audit')
            self.assertEqual(recover.call_count,2)

    def test_duplicate_material_import_across_processes_is_atomic(self):
        import subprocess,sys
        from concurrent.futures import ThreadPoolExecutor
        code="""from pathlib import Path
import json,sys
from core import db
db._ACCOUNTS_JSON=Path(sys.argv[1])/'accounts.json'
records=[{'email':f'parallel-{i}@example.test','code_url':'https://fixture.invalid/code'} for i in range(100)]
print(json.dumps(db.import_generic_api_emails(records)))
"""
        def work(_):
            result=subprocess.run([sys.executable,'-c',code,str(self.root)],capture_output=True,text=True,timeout=20)
            self.assertEqual(result.returncode,0,result.stderr)
            return json.loads(result.stdout)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(work,range(2)))
        self.assertEqual(sum(r[0] for r in results),100)
        self.assertEqual(sum(r[1] for r in results),100)
        self.assertEqual(db.generic_api_email_pool_summary()['total'],100)
