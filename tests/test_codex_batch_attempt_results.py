"""批次明细原因及结果筛选：临时 SQLite、假 worker，不调用授权服务。"""
import json
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from core import codex_batch_service as batch, codex_retry_service as retry, db
from tests import test_codex_batches as existing
from webui.app import create_app


class BatchAttemptResultTests(unittest.TestCase):
    def setUp(self):
        existing.CodexBatchTests.setUp(self)

    def seed_batch(self):
        with batch.closing(batch._connect()) as conn,conn:
            bid=conn.execute("INSERT INTO codex_batches(status,target,workers,free_no_trial,never_succeeded,created_at) VALUES('completed',5,1,0,0,'now')").lastrowid
            for i,status in enumerate(('success','failed','stopped','interrupted','running'),1):
                conn.execute("INSERT INTO codex_batch_attempts(batch_id,account_id,email,status,reason,created_at) VALUES(?,?,?,?,?,'now')",
                             (bid,i,f'u{i}@example.test',status,'' if status=='success' else f'reason-{i}'))
        return bid

    def test_reason_is_recorded_per_attempt_and_not_read_from_current_account(self):
        existing.CodexBatchTests.seed(self,[{}, {}, {}])
        def worker(email,reservation=None,**kwargs):
            retry.release(email,reservation)
            if email.startswith('u1@'):return dict(ok=False,status='invalid_session',message='session invalid_state')
            if email.startswith('u2@'):raise RuntimeError('injected transport failure')
            return dict(ok=True)
        with patch.object(retry,'run_worker',side_effect=worker):
            run=batch.start({'target':1,'workers':1})
            result=existing.CodexBatchTests.wait_batch(self,run['id'])
        self.assertEqual(result['success_count'],1)
        reasons={r['email']:r['reason'] for r in result['attempts']}
        self.assertEqual(reasons['u1@example.test'],'session invalid_state')
        self.assertEqual(reasons['u2@example.test'],'RuntimeError: injected transport failure')
        self.assertEqual(reasons['u3@example.test'],'')
        db.update_account_codex_status('u1@example.test','failed','new unrelated error')
        self.assertEqual(batch.get_batch(run['id'])['attempts'][0]['reason'],'session invalid_state')

    def test_filter_uses_global_sql_pagination_and_preserves_batch_totals(self):
        bid=self.seed_batch()
        self.assertEqual([r['status'] for r in batch.get_batch(bid,status_filter='success')['attempts']],['success'])
        result=batch.get_batch(bid,status_filter='failed',limit=2)
        self.assertEqual([r['status'] for r in result['attempts']],['failed','stopped'])
        after=result['attempts'][-1]['id']
        self.assertEqual([r['status'] for r in batch.get_batch(bid,status_filter='failed',after=after)['attempts']],['interrupted'])
        self.assertEqual((result['success_count'],result['failed_count'],result['attempted_count'],result['filtered_count']),(1,3,5,3))
        self.assertEqual(batch.email_list(bid,status_filter='success'),'u1@example.test')
        self.assertEqual(batch.email_list(bid,status_filter='failed').splitlines(),['u2@example.test','u3@example.test','u4@example.test'])

    def test_complete_is_idempotent_and_recovery_records_why_it_interrupted(self):
        bid=self.seed_batch()
        batch._complete(bid,'u5@example.test','failed','first cause')
        batch._complete(bid,'u5@example.test','failed','wrong overwrite')
        self.assertEqual(batch.get_batch(bid)['attempts'][-1]['reason'],'first cause')
        with batch.closing(batch._connect()) as conn,conn:
            conn.execute("UPDATE codex_batch_attempts SET status='running',reason='' WHERE batch_id=? AND email='u5@example.test'",(bid,))
        batch._recover()
        row=batch.get_batch(bid)['attempts'][-1]
        self.assertEqual(row['status'],'interrupted')
        self.assertIn('中断',row['reason'])

    def test_api_filter_validation_and_download_match_visible_results(self):
        client=create_app(auth_code='audit').test_client();bid=self.seed_batch()
        client.environ_base.update(HTTP_X_AUTH_CODE='audit',HTTP_ACCEPT_ENCODING='identity')
        for suffix in ('?status=success','/emails?status=success'):
            response=client.get(f'/api/codex/batches/{bid}'+suffix)
            self.assertEqual(response.status_code,200)
        data=client.get(f'/api/codex/batches/{bid}?status=failed').json
        self.assertEqual(len(data['attempts']),3)
        self.assertEqual(client.get(f'/api/codex/batches/{bid}/emails?status=failed').text.splitlines(),['u2@example.test','u3@example.test','u4@example.test'])
        for suffix in ('?status=invalid',"/emails?status=' OR 1=1"):
            self.assertEqual(client.get(f'/api/codex/batches/{bid}'+suffix).status_code,400)

    def test_old_attempt_schema_gets_empty_reason_without_guessing_history(self):
        with batch.closing(batch._connect()) as conn,conn:
            conn.executescript("""DROP TABLE codex_batch_attempts;
            CREATE TABLE codex_batch_attempts(id INTEGER PRIMARY KEY AUTOINCREMENT,batch_id INTEGER NOT NULL,
              account_id INTEGER NOT NULL,email TEXT NOT NULL COLLATE NOCASE,status TEXT NOT NULL,
              created_at TEXT NOT NULL,completed_at TEXT,UNIQUE(batch_id,email));
            INSERT INTO codex_batch_attempts(batch_id,account_id,email,status,created_at) VALUES(99,1,'old@example.test','failed','old');""")
        for _ in range(2):
            with patch.object(db,'_SQLITE_READY',False),patch.object(db,'_SQLITE_READY_PATH',None):db._ensure_sqlite()
        with batch.closing(batch._connect()) as conn:
            self.assertEqual(dict(conn.execute('SELECT * FROM codex_batch_attempts WHERE batch_id=99').fetchone())['reason'],'')

    def test_concurrent_process_upgrade_keeps_existing_history(self):
        with batch.closing(batch._connect()) as conn,conn:
            conn.execute('ALTER TABLE codex_batch_attempts DROP COLUMN reason')
        code="from pathlib import Path\nimport sys\nfrom core import db\ndb._ACCOUNTS_JSON=Path(sys.argv[1])/'accounts.json'\ndb._ensure_sqlite()\n"
        def upgrade(_):
            result=subprocess.run([sys.executable,'-c',code,str(self.root)],capture_output=True,text=True,timeout=25)
            self.assertEqual(result.returncode,0,result.stderr)
        with ThreadPoolExecutor(max_workers=2) as pool:list(pool.map(upgrade,range(2)))
        self.assertIsNotNone(db.get_account(100))
