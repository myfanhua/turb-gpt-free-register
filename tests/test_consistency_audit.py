"""分页快照、轮询修订、凭据并发及任务结果写回审计。仅用临时数据/假请求。"""
import json
import sqlite3
import unittest
from unittest.mock import Mock,patch
from core import db,extract_link_service as extract,codex_agent_service as agent
from tests import test_codex_retry_performance as storage
from webui.app import create_app


class ConsistencyAuditTests(unittest.TestCase):
    def setUp(self):
        storage.CodexRetryPerformanceTests.setUp(self)
        self.stack.enter_context(patch('webui.app.svc.submit_registration',return_value=[]))

    def client(self):
        client=create_app(auth_code='audit').test_client()
        client.environ_base.update(HTTP_X_AUTH_CODE='audit',HTTP_ACCEPT_ENCODING='identity')
        return client

    def test_poll_revision_tracks_every_exposed_progress_change_in_same_second(self):
        for field,value in [('extract_link_message','new progress'),('extract_link_long_url','https://fixture.invalid/new'),
                            ('codex_agent_message','new agent progress'),('codex_agent_runtime_id','new-runtime'),
                            ('live_check_status','failed'),('email_change_new_email','new@example.test'),
                            ('has_access_token',True),('codex_agent_has_token',True)]:
            with self.subTest(field=field):
                before=db.list_account_plan_check_statuses(limit=100)
                with db._LOCK,db._account_for_update(1) as row:
                    if field=='has_access_token':row['access_token']='' if row.get('access_token') else 'fixture'
                    elif field=='codex_agent_has_token':row['codex_agent_token']='fixture'
                    else:row[field]=value
                after=db.list_account_plan_check_statuses(limit=100)
                self.assertNotEqual(before['items'],after['items'])
                self.assertNotEqual(before['revision'],after['revision'])

    def test_collection_page_uses_single_snapshot(self):
        original=db._sqlite_conn;deleted=[]
        def connect():
            conn=original()
            def trace(sql):
                if sql.startswith('SELECT payload FROM accounts WHERE') and not deleted:
                    deleted.append(True)
                    with db.closing(original()) as writer,writer:
                        writer.execute('DELETE FROM accounts WHERE id=100')
            conn.set_trace_callback(trace);return conn
        with patch.object(db,'_sqlite_conn',side_effect=connect):
            rows,total,_=db._query_collection_page('accounts',archived=False,limit=100)
        self.assertEqual(total,100);self.assertEqual(len(rows),100)
        self.assertIsNone(db.get_account(100))

    def test_credential_and_ever_success_evidence_commit_together(self):
        with patch.object(db,'_account_line',side_effect=RuntimeError('account serialization failed')):
            with self.assertRaises(RuntimeError):
                db.upsert_codex_credential({'email':'user1@example.test','access_token':'fixture'},'codex-atomic.json')
        with db.closing(db._sqlite_conn()) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM codex_accounts WHERE filename='codex-atomic.json'").fetchone())
        self.assertFalse(db.get_account(1).get('codex_ever_succeeded'))

    def test_archive_preserves_concurrent_credential_refresh(self):
        db.upsert_codex_credential({'email':'user1@example.test','access_token':'before'},'codex-test.json')
        original=db._sqlite_conn;connections=[]
        # Refresh exactly between the old archive implementation's read and separate write connections.
        def connect():
            if len(connections)==1:
                with db.closing(original()) as writer,writer:
                    payload=json.loads(writer.execute("SELECT payload FROM codex_accounts WHERE filename='codex-test.json'").fetchone()[0])
                    payload['access_token']='refreshed'
                    writer.execute("UPDATE codex_accounts SET payload=? WHERE filename='codex-test.json'",(json.dumps(payload),))
            conn=original();connections.append(conn);return conn
        with patch.object(db,'_sqlite_conn',side_effect=connect):
            db.archive_codex('codex-test.json',True)
        # A single atomic connection avoids the injected gap; verify separately below.
        if len(connections)>1:
            self.assertEqual(json.loads(db.read_codex_credential('codex-test.json')[0])['access_token'],'refreshed')
        self.assertEqual(len(connections),1)

    def test_pagination_rejects_bad_and_overflow_parameters(self):
        client=self.client()
        paths=['/api/accounts','/api/accounts/plan-check-status','/api/jobs','/api/outlook','/api/codex','/api/codex/batches/1']
        for path in paths:
            for query in ['page=100000000000000000000000000000000','page=oops','page_size=0','limit=99999999999999999999999999','after=99999999999999999999999999']:
                with self.subTest(path=path,query=query):
                    self.assertEqual(client.get(path+'?'+query).status_code,400)

    def test_query_limit_is_bounded_not_an_unbounded_list_read(self):
        client=self.client()
        with patch.object(db,'list_accounts',return_value=[]) as accounts:
            response=client.get('/api/accounts?limit=1000000')
            self.assertEqual(response.status_code,400)
            accounts.assert_not_called()

    def test_extract_does_not_report_success_if_result_is_rejected(self):
        self.assertTrue(db.claim_account_extract(1,run_id='old'))
        def events(**kwargs):
            with db._LOCK,db._account_for_update(1) as row:
                row['extract_link_run_id']='new';row['extract_link_status']='queued'
            yield 'result',{'result':{'long_url':'https://fixture.invalid/link'}}
        with patch.object(extract,'_QUEUE_SLOTS',Mock()),patch.object(extract,'_create_extract_job',return_value={'job_id':'fake'}),patch.object(extract,'_iter_sse_events',side_effect=events):
            result=extract._run_extract(account_id=1,email='user1@example.test',access_token='fixture',link_type='pix',cdk='fixture',trigger='test',run_id='old')
        self.assertFalse(result['ok'])
        self.assertEqual(db.get_account(1)['extract_link_status'],'queued')

    def test_agent_does_not_report_success_if_result_is_rejected(self):
        self.assertTrue(db.claim_account_codex_agent(1,run_id='old'))
        def create(**kwargs):
            with db._LOCK,db._account_for_update(1) as row:
                row['codex_agent_run_id']='new';row['codex_agent_status']='queued'
            return {'agent_identity':{'agent_runtime_id':'fixture'}}
        with patch('core.codex_agent.create_codex_agent_identity',side_effect=create), \
             patch('core.chatgpt_plan.resolve_plan_check_route',return_value={'proxy':None}), \
             patch('core.chatgpt_plan.open_plan_check_proxy',return_value=(None,None)), \
             patch('core.session.BrowserSession',return_value=Mock()),patch.object(agent,'close_browser_session'), \
             patch.object(agent,'_wait_for_rate_slot'),patch.object(agent,'_agent_request_settings',return_value=(1,1,0)), \
             patch('config.sub2api.SUB2API_AUTO_EXPORT',False):
            result=agent._run_generate(account_id=1,email='user1@example.test',access_token='fixture',trigger='test',verify_task=False,run_id='old')
        self.assertFalse(result['ok'])
        self.assertEqual(db.get_account(1)['codex_agent_status'],'queued')

    def test_export_count_increments_from_two_processes_without_losing_refresh(self):
        import subprocess,sys
        from concurrent.futures import ThreadPoolExecutor
        db.upsert_codex_credential({'email':'user1@example.test','access_token':'fixture'},'codex-parallel.json')
        code="""from pathlib import Path
import sys
from core import db
db._ACCOUNTS_JSON=Path(sys.argv[1])/'accounts.json'
for _ in range(20):db.mark_codex_exported('codex-parallel.json')
"""
        def work(_):
            result=subprocess.run([sys.executable,'-c',code,str(self.root)],capture_output=True,text=True,timeout=20)
            self.assertEqual(result.returncode,0,result.stderr)
        with ThreadPoolExecutor(max_workers=2) as pool:list(pool.map(work,range(2)))
        with db.closing(db._sqlite_conn()) as conn:
            payload=json.loads(conn.execute("SELECT payload FROM codex_accounts WHERE filename='codex-parallel.json'").fetchone()[0])
        self.assertEqual(payload['_exported_count'],40)
        self.assertEqual(payload['access_token'],'fixture')
        db.reset_codex_exported('codex-parallel.json')
        self.assertEqual(json.loads(db.read_codex_credential('codex-parallel.json')[0])['access_token'],'fixture')

    def test_route_id_overflow_rejected_before_database_work(self):
        client=self.client()
        for path in ['/api/accounts/'+str(2**90)+'/secret','/api/jobs/'+str(2**90)+'/log','/api/codex/batches/'+str(2**90)]:
            self.assertEqual(client.get(path).status_code,400,path)

    def test_query_page_filter_aggregate_is_one_pass(self):
        queries=[];original=db._sqlite_conn
        def connect():
            conn=original();conn.set_trace_callback(queries.append);return conn
        with patch.object(db,'_sqlite_conn',side_effect=connect):
            rows,total,latest=db._query_collection_page('accounts',limit=20)
        self.assertEqual((len(rows),total),(20,100))
        self.assertEqual(sum('COUNT(*)' in sql or 'MAX(updated_at)' in sql for sql in queries),1)

    def test_search_special_characters_are_literal_not_sql_wildcards(self):
        db._save_accounts([{'id':1,'email':'with_under@example.test','note':'50% done!'},
                           {'id':2,'email':'withXunder@example.test','note':'500 done'}])
        db.import_generic_api_emails([{'email':'with_under@example.test','code_url':'https://fixture.invalid/code'},
                                     {'email':'withXunder@example.test','code_url':'https://fixture.invalid/code'}])
        db.upsert_codex_credential({'email':'with_under@example.test'},'codex-with_under.json')
        db.upsert_codex_credential({'email':'withXunder@example.test'},'codex-withXunder.json')
        self.assertEqual(len(db.list_accounts(q='with_under')),1)
        self.assertEqual(db.list_accounts_page(q='50%')['total'],1)
        self.assertEqual(db.list_email_pool_page(source='all',q='with_under')['total'],1)
        self.assertEqual(len(db.list_codex_accounts(q='with_under')),1)
        self.assertEqual(len(db.list_accounts(q='done!')),1)

    def test_pool_pagination_read_snapshot_is_consistent_during_delete(self):
        db.import_generic_api_emails([{'email':'pool@example.test','code_url':'https://fixture.invalid/code'}])
        original=db._sqlite_conn;deleted=[]
        def connect():
            conn=original()
            def trace(sql):
                if sql.startswith('SELECT ep.') and ' LIMIT ' in sql and not deleted:
                    deleted.append(True)
                    with db.closing(original()) as writer,writer:
                        writer.execute("DELETE FROM email_pool WHERE source='generic_api'")
            conn.set_trace_callback(trace);return conn
        with patch.object(db,'_sqlite_conn',side_effect=connect):
            result=db.list_email_pool_page(source='generic_api')
        self.assertEqual((result['total'],len(result['items'])),(1,1))
        self.assertTrue(deleted)

    def test_extract_does_not_listen_when_initial_progress_claim_is_rejected(self):
        self.assertTrue(db.claim_account_extract(1,run_id='old'))
        def create(**kwargs):
            with db._LOCK,db._account_for_update(1) as row:
                row['extract_link_run_id']='new';row['extract_link_status']='queued'
            return {'job_id':'old-job'}
        with patch.object(extract,'_create_extract_job',side_effect=create),patch.object(extract,'_iter_sse_events') as stream:
            result=extract._run_extract(account_id=1,email='user1@example.test',access_token='fixture',link_type='pix',cdk='fixture',trigger='test',run_id='old')
        self.assertFalse(result['ok']);stream.assert_not_called()
        self.assertEqual(db.get_account(1)['extract_link_status'],'queued')
