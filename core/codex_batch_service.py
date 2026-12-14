# -*- coding: utf-8 -*-
"""持久化的目标成功数补跑；单批次、按需补位，复用单账号补跑服务。"""
import json
import logging
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
from datetime import date, timedelta

from core import codex_retry_service as retry, db
from core.inspection_lease import acquire_inspection_lease

logger = logging.getLogger(__name__)
ACTIVE = ('running', 'stopping')


def _connect():
    db._ensure_sqlite()
    return db._sqlite_conn()


def ensure_schema():
    # 与其他表共用按数据库路径初始化的入口，轮询不重复执行 DDL。
    db._ensure_sqlite()


def _recover():
    with closing(_connect()) as conn, conn:
        conn.execute("UPDATE codex_batch_attempts SET status='interrupted',reason='服务重启或调度中断，未收到账号结果',completed_at=? "
                     "WHERE status='running'", (db._now(),))
        conn.execute("UPDATE codex_batches SET status='interrupted',completed_at=?,reason=? "
                     "WHERE status IN ('running','stopping')", (db._now(), '服务重启，批次中断；邮箱记录已保留'))


def recover_interrupted():
    ensure_schema()
    lease = acquire_inspection_lease('codex-batch')
    if lease is not None:
        try:
            _recover()
        finally:
            lease.close()


def batch_history(*, page=1, limit=50):
    ensure_schema()
    with closing(_connect()) as conn, conn:
        conn.execute('BEGIN')
        total = conn.execute('SELECT COUNT(*) FROM codex_batches').fetchone()[0]
        pages = max(1, (total + limit - 1) // limit)
        page = min(page, pages)
        rows = [dict(row) for row in conn.execute(
            'SELECT * FROM codex_batches ORDER BY id DESC LIMIT ? OFFSET ?', (limit, (page - 1) * limit))]
        active = conn.execute("SELECT * FROM codex_batches WHERE status IN ('running','stopping') LIMIT 1").fetchone()
        result = dict(batches=rows, total=total, page=page, pages=pages, limit=limit,
                      active_batch=dict(active) if active else None)
    # 调度线程异常退出后，无需重启服务即可释放孤儿状态；活批次仍持有进程锁。
    if active:
        lease = acquire_inspection_lease('codex-batch')
        if lease is not None:
            try:
                _recover()
            finally:
                lease.close()
            return batch_history(page=page, limit=limit)
    return result


def list_batches():
    return batch_history()['batches']


def delete_batch(batch_id):
    """只删除已结束批次及其邮箱明细；事务内检查，绝不改动账号或凭据。"""
    ensure_schema()
    with closing(_connect()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute('SELECT status FROM codex_batches WHERE id=?', (batch_id,)).fetchone()
        if row is None:
            return False
        if row[0] not in ('completed', 'exhausted', 'stopped', 'failed', 'interrupted'):
            raise ValueError('运行中或停止中的批次不能删除，请等待批次结束')
        conn.execute('DELETE FROM codex_batch_attempts WHERE batch_id=?', (batch_id,))
        conn.execute('DELETE FROM codex_batches WHERE id=?', (batch_id,))
        return True


def _attempt_filter(status_filter):
    if status_filter == 'all':
        return ''
    if status_filter == 'success':
        return " AND status='success'"
    if status_filter == 'failed':
        return " AND status NOT IN ('success','running')"
    raise ValueError('结果筛选必须为 all、success 或 failed')


def get_batch(batch_id, *, after=0, limit=100, status_filter='all'):
    condition = _attempt_filter(status_filter)
    ensure_schema()
    with closing(_connect()) as conn, conn:
        conn.execute('BEGIN')
        row = conn.execute('SELECT * FROM codex_batches WHERE id=?', (batch_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        counts = dict(conn.execute('SELECT status,COUNT(*) FROM codex_batch_attempts WHERE batch_id=? GROUP BY status', (batch_id,)))
        result.update(success_count=counts.get('success', 0), running_count=counts.get('running', 0),
                      attempted_count=sum(counts.values()),
                      failed_count=sum(v for k, v in counts.items() if k not in ('success', 'running')))
        result['attempts'] = [dict(r) for r in conn.execute(
            'SELECT id,account_id,email,status,reason,created_at,completed_at FROM codex_batch_attempts '
            'WHERE batch_id=? AND id>?' + condition + ' ORDER BY id LIMIT ?', (batch_id, after, limit))]
        result['filtered_count'] = (result['success_count'] if status_filter == 'success' else
                                    result['failed_count'] if status_filter == 'failed' else result['attempted_count'])
        return result


def email_list(batch_id, *, status_filter='all', require_batch=False):
    condition = _attempt_filter(status_filter)
    with closing(_connect()) as conn, conn:
        conn.execute('BEGIN')
        # 下载的存在性检查和邮箱读取必须使用同一快照，不能先查完整详情再重开连接。
        if require_batch and conn.execute('SELECT 1 FROM codex_batches WHERE id=?', (batch_id,)).fetchone() is None:
            raise LookupError('批次不存在')
        return '\n'.join(r[0] for r in conn.execute(
            'SELECT email FROM codex_batch_attempts WHERE batch_id=?' + condition + ' ORDER BY id', (batch_id,)))


def stop(batch_id, *, require_batch=False):
    with closing(_connect()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        if require_batch and conn.execute('SELECT 1 FROM codex_batches WHERE id=?', (batch_id,)).fetchone() is None:
            raise LookupError('批次不存在')
        return bool(conn.execute("UPDATE codex_batches SET status='stopping' WHERE id=? AND status IN ('running','stopping')",
                                 (batch_id,)).rowcount)


def _status(batch_id):
    with closing(_connect()) as conn:
        row = conn.execute('SELECT status FROM codex_batches WHERE id=?', (batch_id,)).fetchone()
        return row[0] if row else None


def _finish(batch_id, status, reason):
    with closing(_connect()) as conn, conn:
        # worker 已全部退出；写回异常留下的在途明细与批次终态同事务收尾。
        conn.execute("UPDATE codex_batch_attempts SET status='interrupted',reason='调度收尾时未收到账号结果',completed_at=? "
                     "WHERE batch_id=? AND status='running'", (db._now(), batch_id))
        # 停止请求先落库时，完成动作不能再把该批显示成成功。
        conn.execute("UPDATE codex_batches SET status=CASE WHEN status='stopping' THEN 'stopped' ELSE ? END,"
                     "reason=CASE WHEN status='stopping' THEN '用户手动停止' ELSE ? END,completed_at=? "
                     "WHERE id=? AND status IN ('running','stopping')", (status, reason, db._now(), batch_id))


def _eligibility(options):
    where, params = db._account_filter_sql('free_no_trial' if options['free_no_trial'] else None)
    password_where, password_params = db._account_filter_sql(codex_filter='password_registered')
    # 先在数据库排除未完成注册的账号；缺少阶段字段仍可补跑。
    where.append('NOT COALESCE((' + ' AND '.join(password_where) + '), 0)')
    params.extend(password_params)
    where += ["archived=0", "trim(email)<>''",
              "COALESCE(json_extract(payload,'$.codex_batch_excluded'),0)=0",
              "COALESCE(lower(json_extract(payload,'$.codex_status')),'') <>'deactivated'",
              "COALESCE(lower(json_extract(payload,'$.live_check_status')),'')<>'deactivated'"]
    if options['never_succeeded']:
        where += ["COALESCE(json_extract(payload,'$.codex_ever_succeeded'),0)=0",
                  "COALESCE(lower(json_extract(payload,'$.codex_status')),'')<>'success'",
                  "NOT EXISTS (SELECT 1 FROM codex_accounts c WHERE c.email=accounts.email COLLATE NOCASE)"]
    date_from, date_to = options.get('date_from'), options.get('date_to')
    if date_from or date_to:
        where.append("created_at<>''")
    if date_from:
        where.append("created_at>=?")
        params.append(date_from)
    if date_to:
        if date_to == date.max.isoformat():
            where.append("created_at<=?")
            params.append(date_to + "T23:59:59.999999")
        else:
            # 结束日期包含整天，半开区间兼容秒/微秒及 T/空格分隔的本地时间。
            where.append("created_at<?")
            params.append((date.fromisoformat(date_to) + timedelta(days=1)).isoformat())
    return where, params


def _candidates(options):
    where, params = _eligibility(options)
    last = 0
    while True:
        with closing(_connect()) as conn:
            rows = conn.execute('SELECT id,payload FROM accounts WHERE id>? AND ' + ' AND '.join(where)
                                + ' ORDER BY id LIMIT 100', [last, *params]).fetchall()
        if not rows:
            return
        for row in rows:
            last = row['id']
            yield json.loads(row['payload'])


def _claim(batch, account):
    batch_id = batch["id"]
    where, params = _eligibility(batch)
    with closing(_connect()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        if conn.execute('SELECT status FROM codex_batches WHERE id=?', (batch_id,)).fetchone()[0] != 'running':
            return False
        fresh = conn.execute('SELECT payload FROM accounts WHERE id=? AND ' + ' AND '.join(where),
                             [account['id'], *params]).fetchone()
        if fresh is None:
            return False
        if str(json.loads(fresh[0]).get('email') or '').lower() != account['email'].lower():
            return False
        return bool(conn.execute("INSERT OR IGNORE INTO codex_batch_attempts(batch_id,account_id,email,status,created_at) "
                                 "VALUES(?,?,?,'running',?)", (batch_id, account['id'], account['email'], db._now())).rowcount)


def _complete(batch_id, email, status, reason=''):
    with closing(_connect()) as conn, conn:
        conn.execute("UPDATE codex_batch_attempts SET status=?,reason=?,completed_at=? WHERE batch_id=? AND email=? AND status='running'",
                     (status, str(reason or '')[:2000], db._now(), batch_id, email))


def _attempt_result(result):
    if result.get('ok'):
        return 'success', ''
    status = 'stopped' if result.get('status') == 'stopped' else 'failed'
    reason = result.get('message') or result.get('error') or ('用户手动停止' if status == 'stopped' else '授权未完成，未返回具体原因')
    return status, reason


def _run(batch, lease):
    batch_id = batch['id']
    pending = {}
    success = 0
    exhausted = False
    stopped_tokens = set()
    reason = '没有更多符合条件且未占用的账号'
    terminal = 'exhausted'
    try:
        retry.reload_settings()
        candidates = iter(_candidates(batch))
        with ThreadPoolExecutor(max_workers=batch['workers'], thread_name_prefix=f'codex-batch-{batch_id}') as pool:
            try:
                while True:
                    stopping = _status(batch_id) != 'running'
                    if stopping:
                        for email, token in list(pending.values()):
                            if token not in stopped_tokens:
                                retry.request_stop(email, reservation=token)
                                stopped_tokens.add(token)
                    # 限制在途数，全部成功时也不会超过目标。
                    while not stopping and not exhausted and len(pending) < min(batch['workers'], batch['target'] - success):
                        account = next(candidates, None)
                        if account is None:
                            exhausted = True
                            break
                        email = account['email']
                        # 内存占位才代表在途；重启遗留的 retrying 状态不应永久阻塞。
                        token = retry.reserve(email)
                        if not token:
                            stopping = _status(batch_id) != 'running'
                            continue
                        try:
                            if not _claim(batch, account):
                                retry.release(email, token)
                                stopping = _status(batch_id) != 'running'
                                continue
                            if not retry._write_status(email, token, 'retrying'):
                                raise RuntimeError('账号已删除或任务已取消')
                            future = pool.submit(retry.run_worker, email, reservation=token,
                                                 batch_label=f'目标批次 #{batch_id}', reload_config=False)
                            pending[future] = (email, token)
                        except Exception as exc:
                            submission_reason = f'批次提交失败：{type(exc).__name__}: {exc}'
                            try:
                                retry.fail_submission(email, token, submission_reason)
                            except Exception:
                                logger.exception('Codex 批次 #%s 提交失败后的账号状态写回失败，仍保存批次原因', batch_id)
                                retry.release(email, token)
                            _complete(batch_id, email, 'failed', submission_reason)
                            raise
                        stopping = _status(batch_id) != 'running'
                    if not pending:
                        if stopping:
                            terminal, reason = 'stopped', '用户手动停止'
                        elif success >= batch['target']:
                            terminal, reason = 'completed', '已达到目标成功数'
                        break
                    done, _ = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
                    for future in done:
                        email, token = pending[future]
                        try:
                            result = future.result()
                            status, attempt_reason = _attempt_result(result)
                        except Exception as exc:
                            logger.exception('Codex 批次 #%s 账号执行异常', batch_id)
                            status = 'failed'
                            attempt_reason = f'{type(exc).__name__}: {exc}'
                        _complete(batch_id, email, status, attempt_reason)
                        pending.pop(future)
                        success += status == 'success'
            finally:
                # 调度异常也必须收尾，不能留下无人管理的在途任务或占位。
                for email, token in pending.values():
                    retry.request_stop(email, reservation=token)
                for future, (email, token) in pending.items():
                    try:
                        result = future.result()
                        status, attempt_reason = _attempt_result(result)
                    except Exception as exc:
                        status = 'failed'
                        attempt_reason = f'{type(exc).__name__}: {exc}'
                    try:
                        _complete(batch_id, email, status, attempt_reason)
                    except Exception:
                        logger.exception('Codex 批次 #%s 明细写回失败，将标记中断', batch_id)
        _finish(batch_id, terminal, reason)
    except Exception:
        logger.exception('Codex 目标批次 #%s 异常', batch_id)
        _finish(batch_id, 'failed', '批次调度异常，请检查服务日志')
    finally:
        lease.close()


def start(options):
    if not isinstance(options, dict):
        raise ValueError('请求体必须为 JSON 对象')
    target = options.get('target', 1)
    workers = options.get('workers', 3)
    if type(target) is not int or not 1 <= target <= 100000:
        raise ValueError('目标成功数必须为 1–100000 的整数')
    if type(workers) is not int or not 1 <= workers <= 16:
        raise ValueError('并发数必须为 1–16 的整数')
    for key in ('free_no_trial', 'never_succeeded'):
        if type(options.get(key, False)) is not bool:
            raise ValueError('资格选项必须为布尔值')
    dates = {}
    for key in ('date_from', 'date_to'):
        value = options.get(key)
        if value is None or value == '':
            dates[key] = None
            continue
        if not isinstance(value, str) or len(value) != 10:
            raise ValueError('账号创建日期必须为 YYYY-MM-DD')
        try:
            parsed = date.fromisoformat(value)
            if parsed.isoformat() != value:
                raise ValueError()
        except ValueError:
            raise ValueError('账号创建日期必须为有效的 YYYY-MM-DD') from None
        dates[key] = value
    if dates['date_from'] and dates['date_to'] and dates['date_from'] > dates['date_to']:
        raise ValueError('账号创建开始日期不能晚于结束日期')
    ensure_schema()
    lease = acquire_inspection_lease('codex-batch')
    if lease is None:
        raise RuntimeError('已有目标批次正在运行，请先停止或等待结束')
    batch_id = None
    try:
        _recover()
        with closing(_connect()) as conn, conn:
            batch_id = conn.execute("INSERT INTO codex_batches(status,target,workers,free_no_trial,never_succeeded,date_from,date_to,created_at) "
                                    "VALUES('running',?,?,?,?,?,?,?)", (target, workers, options.get('free_no_trial', False),
                                                                  options.get('never_succeeded', False), dates['date_from'], dates['date_to'], db._now())).lastrowid
        batch = get_batch(batch_id)
        threading.Thread(target=_run, args=(batch, lease), daemon=True, name=f'codex-batch-dispatch-{batch_id}').start()
        return batch
    except BaseException:
        if batch_id is not None:
            _finish(batch_id, 'failed', '批次启动失败')
        lease.close()
        raise
