"""SUB JSON 只读匹配导出；凭据均为虚构，数据库位于临时目录。"""
import json
import unittest
from unittest.mock import patch

from core import db, sub_json_export as export
from tests import test_codex_retry_performance as fixture
from webui.app import create_app


def payload(*emails):
    return {'exported_at':'2026-12-12', 'proxies':[], 'accounts':[
        {'name':'account', 'platform':'openai', 'type':'oauth',
         'credentials':{'email':email, 'access_token':'MUST_NOT_IMPORT', 'refresh_token':'MUST_NOT_EXPORT'},
         'extra':{}} for email in emails]}


class SubJsonExportTests(unittest.TestCase):
    def setUp(self):
        fixture.CodexRetryPerformanceTests.setUp(self)
        self.rows = [
            {'id':1,'email':'user1@example.test','email_source':'generic_api',
             'access_token':'LOCAL_TOKEN','password':'MAILBOX_PASSWORD', 'totp_secret':'TOTP1',
             'extra_json':json.dumps({'registration_password':'CHATGPT_PASSWORD'}),
             'created_at':'2026-01-01'},
            {'id':2,'email':'user2@example.test','email_source':'outlook',
             'password':'NOT_CHATGPT_PASSWORD','registration_password':'GPT2','totp_secret':'TOTP2',
             'created_at':'2026-01-01'},
        ]
        db._save_accounts(self.rows)
        db._save_generic_api_emails([{'id':1,'email':'user1@example.test','code_url':'https://mail.example/code?email=user1@example.test'}])
        self.client = create_app(auth_code='test-auth').test_client()
        self.client.environ_base.update(HTTP_X_AUTH_CODE='test-auth',HTTP_ACCEPT_ENCODING='identity')

    def test_standalone_export_page_and_navigation(self):
        response = self.client.get('/exports')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        page = response.get_data(as_text=True)
        self.assertIn('SUB JSON 账号导出', page)
        self.assertIn('exportAccountsFromSubJson(this)', page)
        self.assertNotIn('loadAccounts()', page)
        for ui in ('modern', 'legacy'):
            home = self.client.get('/?ui=' + ui).get_data(as_text=True)
            self.assertIn('href="/exports"', home)
            self.assertNotIn('exportAccountsFromSubJson', home)
            self.assertNotIn('subJsonFile', home)

    def test_export_page_redirects_to_login_without_authorization(self):
        client = create_app(auth_code='test-auth').test_client()
        response = client.get('/exports')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login?next=/exports', response.headers['Location'])

    def test_exact_format_order_deduplication_and_optional_url(self):
        result = export.export_accounts(payload('USER2@example.test','user1@example.test','USER2@example.test'))
        self.assertEqual(result['lines'],[
            'user2@example.test----GPT2----TOTP2',
            'user1@example.test----CHATGPT_PASSWORD----TOTP1----https://mail.example/code?email=user1@example.test'])
        self.assertEqual(result['exported_count'],2)
        self.assertEqual(result['incomplete'],[])
        self.assertNotIn('MAILBOX_PASSWORD','\n'.join(result['lines']))
        self.assertNotIn('LOCAL_TOKEN','\n'.join(result['lines']))

    def test_json_upload_does_not_import_accounts_or_overwrite_credentials(self):
        before = db._load_accounts()
        response = self.client.post('/api/accounts/sub-json-export',json=payload('user1@example.test','missing@example.test'))
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.headers['Cache-Control'],'no-store')
        self.assertEqual(response.get_json()['missing'],['missing@example.test'])
        self.assertEqual(db._load_accounts(),before)
        self.assertIsNone(db.get_account_by_email('missing@example.test'))

    def test_missing_fields_remain_empty_and_are_reported(self):
        self.rows[0].update(extra_json='{}',totp_secret='')
        db._save_accounts(self.rows)
        db._save_generic_api_emails([])
        result = export.export_accounts(payload('user1@example.test'))
        self.assertEqual(result['lines'],['user1@example.test------------'])
        self.assertEqual(result['incomplete'],[{'email':'user1@example.test','fields':['密码','2FA','接码 URL']}])

    def test_saved_material_url_is_used_when_pool_is_missing(self):
        db._save_generic_api_emails([])
        self.rows[0]['original_email_line']='user1@example.test----https://old-mail.example/code?key=saved'
        db._save_accounts(self.rows)
        result = export.export_accounts(payload('user1@example.test'))
        self.assertTrue(result['lines'][0].endswith('----https://old-mail.example/code?key=saved'))
        self.rows[0]['original_email_line']='other@example.test----https://wrong.example/code'
        db._save_accounts(self.rows)
        result = export.export_accounts(payload('user1@example.test'))
        self.assertTrue(result['lines'][0].endswith('----'))
        self.assertEqual(result['incomplete'][0]['fields'],['接码 URL'])

    def test_invalid_rows_are_reported_and_valid_email_order_is_preserved(self):
        data=payload('user2@example.test',' user1@example.test ','user2@example.test')
        data['accounts'] += [None,{}, {'credentials':{'email':'bad\n@example.test'}},
                             {'credentials':{'email':12}}, {'credentials':{'email':'@example.test'}}]
        emails,invalid=export.extract_emails(data)
        self.assertEqual(emails,['user2@example.test','user1@example.test'])
        self.assertEqual(invalid,[4,5,6,7,8])

    def test_invalid_json_structure_and_limits_return_errors(self):
        for data in ([],{}, {'accounts':[]}, {'accounts':{}},
                     {'accounts':[{}]*(export.MAX_ACCOUNTS+1)}):
            with self.subTest(type=type(data).__name__):
                response=self.client.post('/api/accounts/sub-json-export',json=data)
                self.assertEqual(response.status_code,400)
        response=self.client.post('/api/accounts/sub-json-export',data=b'not-json',content_type='application/json')
        self.assertEqual(response.status_code,400)
        response=self.client.post('/api/accounts/sub-json-export',data=b' '*(export.MAX_JSON_BYTES+1),content_type='application/json')
        self.assertEqual(response.status_code,413)

    def test_authentication_is_required(self):
        client=create_app(auth_code='test-auth').test_client()
        response=client.post('/api/accounts/sub-json-export',json=payload('user1@example.test'))
        self.assertIn(response.status_code,(401,403))

    def test_field_newlines_are_rejected_without_exposing_secrets(self):
        self.rows[0]['extra_json']=json.dumps({'registration_password':'PASSWORD\nINJECTION'})
        db._save_accounts(self.rows)
        response=self.client.post('/api/accounts/sub-json-export',json=payload('user1@example.test'))
        self.assertEqual(response.status_code,400)
        self.assertNotIn('PASSWORD',response.get_data(as_text=True))

    def test_non_object_metadata_uses_saved_top_level_password(self):
        self.rows[0]['registration_password'] = 'fallback-password'
        for raw in ('[]', 'null', 'true', '12', '"text"', '{bad json'):
            with self.subTest(metadata=raw):
                self.rows[0]['extra_json'] = raw
                db._save_accounts(self.rows)
                response = self.client.post('/api/accounts/sub-json-export', json=payload('user1@example.test'))
                self.assertEqual(response.status_code, 200)
                self.assertIn('----fallback-password----TOTP1----', response.get_json()['lines'][0])

    def test_legacy_url_is_normalized_without_writing_pool(self):
        db._save_generic_api_emails([{'id':1, 'email':'user1@example.test', 'code_url':'---https://mail.example/code'}])
        with patch.object(db, '_load_generic_api_emails', side_effect=AssertionError('full pool load')):
            result = export.export_accounts(payload('user1@example.test'))
        self.assertTrue(result['lines'][0].endswith('----https://mail.example/code'))
        self.assertEqual(db._load_collection('generic_api')[0]['code_url'], '---https://mail.example/code')
        db._save_generic_api_emails([])
        self.rows[0]['original_email_line'] = 'user1@example.test-------https://old.example/code'
        db._save_accounts(self.rows)
        result = export.export_accounts(payload('user1@example.test'))
        self.assertTrue(result['lines'][0].endswith('----https://old.example/code'))

    def test_delimiter_conflicts_fail_explicitly_without_leaking_field_values(self):
        import copy
        original = copy.deepcopy(self.rows)
        for field in ('email', 'registration_password', 'totp_secret', 'code_url'):
            with self.subTest(field=field):
                rows = copy.deepcopy(original)
                url = 'https://mail.example/code'
                if field == 'email':
                    rows[0]['email'] = 'user----1@example.test'
                elif field == 'registration_password':
                    rows[0]['extra_json'] = json.dumps({'registration_password':'SECRET_LEFT----SECRET_RIGHT'})
                elif field == 'totp_secret':
                    rows[0]['totp_secret'] = 'SECRET_LEFT----SECRET_RIGHT'
                else:
                    url += '?key=SECRET_LEFT----SECRET_RIGHT'
                db._save_accounts(rows)
                db._save_generic_api_emails([{'id':1, 'email':rows[0]['email'], 'code_url':url}])
                response = self.client.post('/api/accounts/sub-json-export', json=payload(rows[0]['email'], rows[1]['email']))
                self.assertEqual(response.status_code, 400)
                self.assertIn('分隔符', response.get_json()['error'])
                self.assertNotIn('SECRET_LEFT', response.get_data(as_text=True))

    def test_large_lookup_is_chunked_read_only_and_never_loads_full_pools(self):
        count=1201
        db._save_accounts([{'id':i,'email':f'user{i}@example.test','email_source':'generic_api',
                           'registration_password':'pw','totp_secret':'secret'} for i in range(1,count+1)])
        db._save_generic_api_emails([{'id':i,'email':f'user{i}@example.test','code_url':f'https://mail.example/{i}'} for i in range(1,count+1)])
        statements=[]
        connect=db._sqlite_conn
        def traced():
            conn=connect();conn.set_trace_callback(statements.append);return conn
        with patch.object(db,'_sqlite_conn',side_effect=traced), \
             patch.object(db,'_load_accounts',side_effect=AssertionError('full accounts load')), \
             patch.object(db,'_load_generic_api_emails',side_effect=AssertionError('full pool load')):
            result=export.export_accounts(payload(*(f'user{i}@example.test' for i in range(1,count+1))))
        self.assertEqual(result['exported_count'],count)
        self.assertEqual(sum(sql.startswith('SELECT email,payload FROM accounts ') for sql in statements),3)
        self.assertEqual(sum(sql.startswith('SELECT email,payload FROM email_pool ') for sql in statements),3)
        self.assertFalse(any(sql.startswith(('UPDATE ','INSERT ','DELETE ')) for sql in statements))
        self.assertEqual(result['lines'][-1],f'user{count}@example.test----pw----secret----https://mail.example/{count}')


if __name__=='__main__':
    unittest.main()
