"""目标批次账号创建日期筛选：临时 SQLite、假 worker、旧库升级。"""
import json
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from core import codex_batch_service as batch, codex_retry_service as retry, db
from tests import test_codex_retry_performance as storage
from webui.app import create_app


class CodexBatchDateTests(unittest.TestCase):
    def setUp(self):
        storage.CodexRetryPerformanceTests.setUp(self)
        self.stack.enter_context(patch.object(retry, 'reload_settings'))
        self.stack.enter_context(patch.object(retry, '_LOG_DIR', self.root/'retry-logs'))

    def seed(self):
        dates=['2026-12-11T23:59:59.999999', '2026-12-12T00:00:00',
               '2026-12-13T23:59:59.999999', '2026-12-14T00:00:00',
               '2026-12-13 12:34:56', '2026-12-12', '']
        db._save_accounts([dict(id=i,email=f'd{i}@example.test',created_at=value,codex_status='failed')
                           for i,value in enumerate(dates,1)])

    def candidates(self,**dates):
        return [r['id'] for r in batch._candidates(dict(free_no_trial=False,never_succeeded=False,**dates))]

    def wait_batch(self,batch_id):
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            row=batch.get_batch(batch_id)
            if row['status'] not in batch.ACTIVE:
                lease=batch.acquire_inspection_lease('codex-batch')
                if lease:
                    lease.close();return row
            time.sleep(.01)
        self.fail('batch did not finish')

    def fake_worker(self,email,reservation=None,**kwargs):
        retry.release(email,reservation)
        return {'ok':True,'status':'success'}

    def test_inclusive_days_single_sided_and_empty_no_restriction(self):
        self.seed()
        self.assertEqual(self.candidates(),[1,2,3,4,5,6,7])
        self.assertEqual(self.candidates(date_from=None,date_to=None),[1,2,3,4,5,6,7])
        self.assertEqual(self.candidates(date_from='2026-12-12',date_to='2026-12-13'),[2,3,5,6])
        self.assertEqual(self.candidates(date_from='2026-12-13'),[3,4,5])
        self.assertEqual(self.candidates(date_to='2026-12-12'),[1,2,6])
        self.assertEqual(self.candidates(date_from='2026-12-12',date_to='2026-12-12'),[2,6])

    def test_invalid_dates_rejected_before_leasing_or_starting(self):
        invalid=[{'date_from':'2026-02-30'}, {'date_to':'2026-13-01'}, {'date_from':'2026-1-01'},
                 {'date_from':'2026-12-13T00:00:00'}, {'date_to':True}, {'date_from':12},
                 {'date_from':[]}, {'date_from':'2026-12-14','date_to':'2026-12-13'},
                 {'date_from':'0000-01-01'}, {'date_to':'2026-12-13\n'}]
        with patch.object(batch,'acquire_inspection_lease',side_effect=AssertionError('must validate before lease')):
            for options in invalid:
                with self.subTest(options=options),self.assertRaises(ValueError):batch.start({'target':1,**options})

    def test_filtered_dispatch_and_history_preserve_dates(self):
        self.seed()
        with patch.object(retry,'run_worker',side_effect=self.fake_worker):
            started=batch.start({'target':10,'workers':3,'date_from':'2026-12-12','date_to':'2026-12-13'})
            row=self.wait_batch(started['id'])
        self.assertEqual((row['status'],row['success_count'],row['attempted_count']),('exhausted',4,4))
        self.assertEqual({r['account_id'] for r in row['attempts']},{2,3,5,6})
        self.assertEqual((row['date_from'],row['date_to']),('2026-12-12','2026-12-13'))
        history=batch.batch_history()['batches'][0]
        self.assertEqual(history['date_from'],row['date_from'])
        self.assertEqual(len(batch.email_list(row['id']).splitlines()),4)

    def test_date_and_existing_eligibility_intersect(self):
        self.seed()
        with db._LOCK,db._account_for_update(2) as row:row.update(plan_type='free',eligible_promo_campaigns={})
        with db._LOCK,db._account_for_update(3) as row:row.update(plan_type='free',eligible_promo_campaigns={},codex_ever_succeeded=True)
        with db._LOCK,db._account_for_update(1) as row:row.update(plan_type='free',eligible_promo_campaigns={})
        options=dict(free_no_trial=True,never_succeeded=True,date_from='2026-12-12',date_to='2026-12-13')
        self.assertEqual([r['id'] for r in batch._candidates(options)],[2])

    def test_fresh_claim_revalidates_creation_range(self):
        self.seed()
        with patch.object(retry,'run_worker',side_effect=self.fake_worker):
            row=self.wait_batch(batch.start({'target':1,'date_from':'2026-12-12','date_to':'2026-12-13'})['id'])
        # Create a new live batch directly to isolate the claim transaction.
        with batch.closing(batch._connect()) as conn,conn:
            run_id=conn.execute("INSERT INTO codex_batches(status,target,workers,free_no_trial,never_succeeded,date_from,date_to,created_at) VALUES('running',1,1,0,0,'2026-12-12','2026-12-13','now')").lastrowid
        run=batch.get_batch(run_id);account=next(iter(batch._candidates(run)))
        with db._LOCK,db._account_for_update(account['id']) as current:current['created_at']='2026-01-01'
        self.assertFalse(batch._claim(run,account))
        self.assertEqual(batch.get_batch(run_id)['attempted_count'],0)

    def old_schema(self):
        with batch.closing(batch._connect()) as conn,conn:
            conn.executescript("""DROP TABLE codex_batches;
            CREATE TABLE codex_batches(id INTEGER PRIMARY KEY AUTOINCREMENT,status TEXT NOT NULL,target INTEGER NOT NULL,
                workers INTEGER NOT NULL,free_no_trial INTEGER NOT NULL,never_succeeded INTEGER NOT NULL,
                created_at TEXT NOT NULL,completed_at TEXT,reason TEXT NOT NULL DEFAULT '');
            INSERT INTO codex_batches(id,status,target,workers,free_no_trial,never_succeeded,created_at)
                VALUES(99,'completed',1,1,0,0,'2026-01-01');""")

    def test_legacy_table_migration_preserves_history_and_accounts(self):
        self.old_schema();before=db.get_account(100)
        with patch.object(db,'_SQLITE_READY',False),patch.object(db,'_SQLITE_READY_PATH',None):db._ensure_sqlite()
        row=batch.get_batch(99)
        self.assertEqual((row['status'],row['date_from'],row['date_to']),('completed',None,None))
        self.assertEqual(db.get_account(100),before)
        with patch.object(db,'_SQLITE_READY',False),patch.object(db,'_SQLITE_READY_PATH',None):db._ensure_sqlite()
        self.assertEqual(batch.get_batch(99)['created_at'],'2026-01-01')

    def test_two_process_schema_upgrade_is_idempotent(self):
        self.old_schema()
        code="""from pathlib import Path
import sys
from core import db
db._ACCOUNTS_JSON=Path(sys.argv[1])/'accounts.json'
db._ensure_sqlite()
"""
        def upgrade(_):
            result=subprocess.run([sys.executable,'-c',code,str(self.root)],capture_output=True,text=True,timeout=20)
            self.assertEqual(result.returncode,0,result.stderr)
        with ThreadPoolExecutor(max_workers=2) as pool:list(pool.map(upgrade,range(2)))
        self.assertIsNone(batch.get_batch(99)['date_to'])

    def test_extreme_last_day_and_leap_day(self):
        db._save_accounts([dict(id=1,email='one@example.test',created_at='9999-12-31T23:59:59.999999'),
                           dict(id=2,email='two@example.test',created_at='2024-02-29T12:00:00')])
        self.assertEqual(self.candidates(date_from='9999-12-31',date_to='9999-12-31'),[1])
        self.assertEqual(self.candidates(date_from='2024-02-29',date_to='2024-02-29'),[2])

    def test_api_validates_and_roundtrips_dates_and_empty_values(self):
        self.seed();client=create_app(auth_code='audit').test_client();client.environ_base.update(HTTP_X_AUTH_CODE='audit')
        self.assertEqual(client.post('/api/codex/batches',json={'target':1,'date_to':'invalid'}).status_code,400)
        with patch.object(retry,'run_worker',side_effect=self.fake_worker):
            response=client.post('/api/codex/batches',json={'target':1,'date_from':'2026-12-12','date_to':'2026-12-13'})
            self.assertEqual(response.status_code,202);row=self.wait_batch(response.json['id'])
        detail=client.get(f"/api/codex/batches/{row['id']}").json
        self.assertEqual((detail['date_from'],detail['date_to']),('2026-12-12','2026-12-13'))
        with patch.object(retry,'run_worker',side_effect=self.fake_worker):
            row=self.wait_batch(batch.start({'target':1,'date_from':'','date_to':None})['id'])
        self.assertIsNone(row['date_from']);self.assertIsNone(row['date_to'])

    def test_date_filter_does_not_load_full_account_collection(self):
        self.seed()
        with patch.object(db,'_load_accounts',side_effect=AssertionError('full read')):
            self.assertEqual(self.candidates(date_from='2026-12-12',date_to='2026-12-13'),[2,3,5,6])
