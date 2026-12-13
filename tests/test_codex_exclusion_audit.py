"""排除名单稀疏索引与升级回归；仅临时 SQLite。"""
import unittest
from unittest.mock import patch
from core import db
from tests import test_codex_retry_performance as storage

PREDICATE="COALESCE(json_extract(payload,'$.codex_batch_excluded'),0)=1"
INDEX='idx_accounts_codex_batch_excluded'


class ExclusionQueryAuditTests(unittest.TestCase):
    def setUp(self):
        storage.CodexRetryPerformanceTests.setUp(self)

    def test_sparse_list_and_count_use_index_not_full_account_payload_scan(self):
        db._save_accounts([dict(id=i,email=f'u{i}@example.test',access_token='x'*2048,
                                codex_batch_excluded=(i%1000==0)) for i in range(1,10001)])
        with db.closing(db._sqlite_conn()) as conn:
            for sql in ('SELECT COUNT(*) FROM accounts WHERE '+PREDICATE,
                        'SELECT id,email FROM accounts WHERE '+PREDICATE+' ORDER BY id DESC LIMIT 50'):
                plan='; '.join(r['detail'] for r in conn.execute('EXPLAIN QUERY PLAN '+sql))
                steps=[0]
                def progress():steps[0]+=1;return 0
                conn.set_progress_handler(progress,1)
                conn.execute(sql).fetchall()
                conn.set_progress_handler(None,0)
                print(f'exclusion-query plan={plan} vm_steps={steps[0]}')
                self.assertIn(INDEX,plan)
                self.assertLess(steps[0],500)
        self.assertEqual(db.codex_batch_exclusions()['total'],10)

    def test_existing_db_upgrade_is_idempotent_and_flag_changes_update_index(self):
        db.update_account_codex_status('user1@example.test','invalid_session','session expired')
        with db.closing(db._sqlite_conn()) as conn,conn:
            conn.execute('DROP INDEX IF EXISTS '+INDEX)
        for _ in range(2):
            with patch.object(db,'_SQLITE_READY',False),patch.object(db,'_SQLITE_READY_PATH',None):
                db._ensure_sqlite()
            self.assertEqual(db.codex_batch_exclusions()['total'],1)
        db.clear_codex_batch_exclusions([1])
        self.assertEqual(db.codex_batch_exclusions()['total'],0)
        db.update_account_codex_status('user2@example.test','invalid_session','session expired')
        self.assertEqual([r['id'] for r in db.codex_batch_exclusions()['accounts']],[2])
        self.assertEqual(db.get_account(1)['access_token'],'token')
