"""补跑任务归属、停止、失败清理及批次配置加载回归；无外部请求。"""
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

from core import codex_retry_service as queue, db, codex_oauth
from tests import test_codex_retry_performance as performance
from webui.app import create_app


class CodexRetryQueueTests(unittest.TestCase):
    def setUp(self):
        performance.CodexRetryPerformanceTests.setUp(self)
        self.stack.enter_context(patch.object(queue, '_LOG_DIR', self.root/'retry-logs'))
        self.client = create_app(auth_code='test-auth').test_client()
        self.client.environ_base.update(HTTP_X_AUTH_CODE='test-auth', HTTP_ACCEPT_ENCODING='identity')

    def test_concurrent_reserve_accepts_only_one_before_database_status_changes(self):
        with patch.object(db, 'get_account_by_email', side_effect=AssertionError('must not consult stale DB state')):
            with ThreadPoolExecutor(max_workers=12) as pool:
                tokens = list(pool.map(lambda _: queue.reserve('user1@example.test'), range(40)))
        self.assertEqual(sum(bool(token) for token in tokens), 1)
        queue._RESERVED_AT['user1@example.test'] -= 3600
        self.assertIsNone(queue.reserve('user1@example.test'))

    def test_stopped_queued_task_cannot_run_or_release_a_new_reservation(self):
        email = 'user1@example.test'
        old = queue.reserve(email)
        queue.request_stop(email)
        new = queue.reserve(email)
        self.assertTrue(new)
        self.assertNotEqual(old, new)
        with patch.object(codex_oauth, 'run_codex_oauth') as oauth:
            result = queue.run_worker(email, reservation=old)
        self.assertEqual(result['status'], 'stopped')
        oauth.assert_not_called()
        self.assertFalse(queue.release(email, old))
        self.assertTrue(queue.is_retrying(email))
        self.assertEqual(queue._RESERVATIONS[email], new)
        queue.fail_submission(email, old, 'old submission failed')
        self.assertEqual(queue._RESERVATIONS[email], new)

    def test_running_stop_keeps_reservation_until_worker_exits(self):
        email = 'user1@example.test'
        token = queue.reserve(email)
        entered, finish = threading.Event(), threading.Event()
        def oauth(*args, **kwargs):
            entered.set()
            self.assertTrue(finish.wait(5))
            return {'ok': True, 'status': 'success'}
        with patch.object(codex_oauth, 'run_codex_oauth', side_effect=oauth), \
             patch.object(queue, 'reload_settings'), patch.object(queue, '_async_raise', return_value=False):
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(queue.run_worker, email, reservation=token)
                try:
                    self.assertTrue(entered.wait(5))
                    queue.request_stop(email)
                    self.assertIsNone(queue.reserve(email))
                    self.assertFalse(queue.release(email))
                    self.assertEqual(db.get_account(1)['codex_status'], 'stopped')
                finally:
                    finish.set()
                self.assertEqual(future.result(timeout=5)['status'], 'stopped')
        self.assertFalse(queue.is_retrying(email))
        self.assertEqual(db.get_account(1)['codex_status'], 'stopped')
        self.assertTrue(queue.reserve(email))

    def test_bulk_failures_release_reservations_and_mark_failed(self):
        for phase in ('log', 'thread', 'database'):
            with self.subTest(phase=phase):
                fake_path = MagicMock()
                if phase == 'log':
                    fake_path.write_text.side_effect = OSError('disk failure')
                original = db.update_account_codex_status
                def write(email, status, error=None):
                    if phase == 'database' and status == 'retrying':
                        raise OSError('database busy')
                    return original(email, status, error)
                with patch.object(queue, 'log_path', return_value=fake_path), \
                     patch.object(db, 'update_account_codex_status', side_effect=write), \
                     patch('webui.app.threading.Thread') as thread:
                    if phase == 'thread':
                        thread.return_value.start.side_effect = RuntimeError('thread capacity')
                    response = self.client.post('/api/codex/retry-bulk', json={'account_ids':[1,2], 'workers':2})
                self.assertEqual(response.status_code, 500)
                self.assertFalse(queue._RETRYING)
                self.assertFalse(queue._RESERVATIONS)
                self.assertEqual(db.get_account(1)['codex_status'], 'failed')
                self.assertNotIn('retrying', [db.get_account(i)['codex_status'] for i in (1,2)])

    def test_reset_queued_task_invalidates_old_future(self):
        email = 'user1@example.test'
        old = queue.reserve(email)
        response = self.client.post('/api/codex/reset-retrying', json={'email': email})
        self.assertEqual(response.status_code, 200)
        new = queue.reserve(email)
        self.assertNotEqual(old, new)
        self.assertEqual(queue.run_worker(email, reservation=old)['status'], 'stopped')
        self.assertEqual(queue._RESERVATIONS[email], new)

    def test_reset_running_task_is_rejected_without_changing_state(self):
        email = 'user1@example.test'
        token = queue.reserve(email)
        queue._RUNNING_THREADS[email] = threading.get_ident()
        db.update_account_codex_status(email, 'retrying')
        response = self.client.post('/api/codex/reset-retrying', json={'email': email})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(db.get_account(1)['codex_status'], 'retrying')
        self.assertEqual(queue._RESERVATIONS[email], token)

    def test_standard_job_stop_propagates_and_releases_reservation(self):
        from core.registration_service import StopRequested
        email = 'user1@example.test'
        token = queue.reserve(email)
        with patch.object(queue, 'reload_settings'), \
             patch.object(codex_oauth, 'run_codex_oauth', side_effect=StopRequested('stop')):
            with self.assertRaises(StopRequested):
                queue.run_worker(email, reservation=token)
        self.assertFalse(queue.is_retrying(email))
        self.assertEqual(db.get_account(1)['codex_status'], 'stopped')

    def test_worker_start_failure_cleans_owned_reservation(self):
        class FailingThreads(dict):
            def __setitem__(self, key, value):
                super().__setitem__(key, value)
                raise RuntimeError('start bookkeeping failed')
        email = 'user1@example.test'
        token = queue.reserve(email)
        with patch.object(queue, '_RUNNING_THREADS', FailingThreads()):
            result = queue.run_worker(email, reservation=token)
        self.assertFalse(result['ok'])
        self.assertFalse(queue.is_retrying(email))
        self.assertEqual(db.get_account(1)['codex_status'], 'failed')

    def test_standard_job_creation_failure_releases_reservation(self):
        from core import registration_service as service
        with patch.object(service.db, 'get_job', return_value={'id': 123, 'status':'failed'}), \
             patch.object(service, 'get_retry_info', return_value={'retryable':True, 'retry_action':'codex'}), \
             patch.object(service, '_account_for_job', return_value=db.get_account(1)), \
             patch.object(service.db, 'create_retry_job', side_effect=OSError('database failure')):
            result = service.retry_job(123)
        self.assertEqual(result['status'], 500)
        self.assertFalse(queue._RESERVATIONS)

    def test_single_thread_failure_is_cleaned_up(self):
        with patch('webui.app.threading.Thread') as thread:
            thread.return_value.start.side_effect = RuntimeError('thread capacity')
            response = self.client.post('/api/codex/retry', json={'email':'user1@example.test'})
        self.assertEqual(response.status_code, 500)
        self.assertFalse(queue.is_retrying('user1@example.test'))
        self.assertEqual(db.get_account(1)['codex_status'], 'failed')

    def submit_without_starting_dispatch(self):
        with patch('webui.app.threading.Thread') as thread:
            response = self.client.post('/api/codex/retry-bulk', json={'account_ids':[1,2,3], 'workers':2})
            invocation = thread.call_args
        self.assertEqual(response.status_code, 200)
        self.assertTrue(all('reservation' not in item for item in response.get_json()['started']))
        return invocation.kwargs['target'], invocation.kwargs['args']

    def test_batch_reloads_config_once_not_once_per_account(self):
        target, args = self.submit_without_starting_dispatch()
        with patch.object(queue, 'reload_settings') as reload_config, \
             patch.object(codex_oauth, 'run_codex_oauth', return_value={'ok':True,'status':'success'}) as oauth:
            target(*args)
        reload_config.assert_called_once()
        self.assertEqual(oauth.call_count, 3)
        self.assertFalse(queue._RESERVATIONS)
        self.assertTrue(all(db.get_account(i)['codex_status'] == 'success' for i in (1,2,3)))

    def test_executor_creation_failure_cleans_entire_batch(self):
        target, args = self.submit_without_starting_dispatch()
        with patch.object(queue, 'reload_settings'), \
             patch('concurrent.futures.ThreadPoolExecutor', side_effect=RuntimeError('capacity')):
            target(*args)
        self.assertFalse(queue._RESERVATIONS)
        self.assertTrue(all(db.get_account(i)['codex_status'] == 'failed' for i in (1,2,3)))

    def test_executor_partial_submission_failure_does_not_leave_queued_accounts(self):
        target, args = self.submit_without_starting_dispatch()
        original = ThreadPoolExecutor.submit
        submitted = []
        def submit(executor, *a, **kw):
            if submitted:
                raise RuntimeError('partial submission failure')
            submitted.append(True)
            return original(executor, *a, **kw)
        with patch.object(queue, 'reload_settings'), \
             patch.object(codex_oauth, 'run_codex_oauth', return_value={'ok':True,'status':'success'}), \
             patch.object(ThreadPoolExecutor, 'submit', submit):
            target(*args)
        self.assertFalse(queue._RESERVATIONS)
        self.assertEqual(db.get_account(1)['codex_status'], 'success')
        self.assertTrue(all(db.get_account(i)['codex_status']=='failed' for i in (2,3)))


if __name__ == '__main__':
    unittest.main()
