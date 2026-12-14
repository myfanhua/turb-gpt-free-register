# -*- coding: utf-8 -*-
"""本地短信号池：取号即占用，异常号不自动回收，避免并发重复使用。"""
import re
from contextlib import contextmanager, closing
from urllib.parse import urlsplit

from core import db


@contextmanager
def _connection():
    with closing(db._sqlite_conn()) as conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS local_sms_pool (
            id INTEGER PRIMARY KEY, phone TEXT NOT NULL UNIQUE, sms_url TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'unused', failure_reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL, used_at TEXT, updated_at TEXT NOT NULL)''')
        # 删除后保留 ID 水位，避免旧任务的 activation_id 指向重新导入的新号码。
        conn.execute("""CREATE TABLE IF NOT EXISTS local_sms_pool_meta (
            id INTEGER PRIMARY KEY CHECK(id=1), high_watermark INTEGER NOT NULL)""")
        conn.execute('CREATE INDEX IF NOT EXISTS local_sms_pool_status_id ON local_sms_pool(status,id)')
        with conn:
            yield conn


def import_numbers(text):
    if not isinstance(text, str) or len(text.encode('utf-8')) > 2 * 1024 * 1024:
        raise ValueError('请导入不超过 2MB 的文本')
    rows, errors = [], []
    for line_no, line in enumerate(text.lstrip('\ufeff').splitlines(), 1):
        if not line.strip():
            continue
        match = re.fullmatch(r'\s*(\+?[1-9][0-9]{5,14})\s*(?:\||-+)\s*(https?://\S+)\s*', line)
        if not match:
            errors.append({'line': line_no, 'reason': '格式应为 号码|接码URL 或 号码----接码URL'})
            continue
        phone, url = match.groups()
        try:
            parsed = urlsplit(url)
            valid = parsed.hostname and not parsed.username and not parsed.password and parsed.port != 0
        except ValueError:
            valid = False
        if not valid or len(url) > 4096:
            errors.append({'line': line_no, 'reason': '接码 URL 无效或包含用户凭据'})
            continue
        # 裸的中国大陆手机号自动补 86；其它号码须携带国家码。
        phone = phone.lstrip('+') if phone.startswith('+') else ('86' + phone if re.fullmatch(r'1[3-9][0-9]{9}', phone) else phone)
        rows.append((phone, url))
    added = 0
    with _connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        next_id = conn.execute("""SELECT MAX(value)+1 FROM (
            SELECT COALESCE(MAX(id),0) AS value FROM local_sms_pool
            UNION ALL SELECT high_watermark FROM local_sms_pool_meta)""").fetchone()[0]
        for phone, url in rows:
            inserted = conn.execute('''INSERT OR IGNORE INTO local_sms_pool
                (id,phone,sms_url,created_at,updated_at) VALUES (?,?,?,?,?)''',
                (next_id, phone, url, db._now(), db._now())).rowcount
            added += inserted
            next_id += inserted
    return {'added': added, 'duplicates': len(rows) - added, 'errors': errors}


def list_numbers(status='', limit=100, offset=0):
    _validate_status(status)
    if limit < 1 or limit > 500 or offset < 0:
        raise ValueError('分页参数无效')
    with _connection() as conn:
        counts = dict.fromkeys(('unused', 'used', 'error'), 0)
        counts.update({r['status']: r['n'] for r in conn.execute('SELECT status,COUNT(*) n FROM local_sms_pool GROUP BY status')})
        where, args = ('WHERE status=?', [status]) if status else ('', [])
        # 接码链接携带 token，不返回到列表、日志或错误响应。
        items = [dict(r) for r in conn.execute(f'''SELECT id,phone,status,failure_reason,created_at,used_at,updated_at
            FROM local_sms_pool {where} ORDER BY id DESC LIMIT ? OFFSET ?''', [*args, limit, offset])]
    return {'items': items, 'counts': counts, 'total': counts[status] if status else sum(counts.values())}


def acquire():
    with _connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute("SELECT id,phone FROM local_sms_pool WHERE status='unused' ORDER BY id LIMIT 1").fetchone()
        if row is None:
            return None
        conn.execute("UPDATE local_sms_pool SET status='used',used_at=?,updated_at=? WHERE id=?", (db._now(), db._now(), row['id']))
        return 'local:' + str(row['id']), row['phone']


def get_url(activation_id):
    with _connection() as conn:
        row = conn.execute("SELECT sms_url FROM local_sms_pool WHERE id=? AND status='used'", (activation_id.removeprefix('local:'),)).fetchone()
        if row is None:
            raise ValueError('本地号码未分配或已异常')
        return row['sms_url']


def fail(activation_id, reason):
    # 上游异常可能带请求地址，去掉 URL，避免 token 落入失败原因。
    reason = re.sub(r'https?://\S+', '[接码地址已隐藏]', str(reason))[:500] or '号码验证取消或中断'
    with _connection() as conn:
        conn.execute("""UPDATE local_sms_pool SET status='error',failure_reason=?,updated_at=?
            WHERE id=? AND status='used'""", (reason, db._now(), activation_id.removeprefix('local:')))


def _validate_status(status):
    if status not in ('', 'unused', 'used', 'error'):
        raise ValueError('状态应为 unused、used 或 error')


def export_numbers(status=''):
    """校验筛选后返回分批迭代器；响应关闭时释放游标及连接。"""
    _validate_status(status)
    where, args = ('WHERE status=?', [status]) if status else ('', [])

    def generate():
        with _connection() as conn:
            cursor = conn.execute(f'SELECT phone,sms_url FROM local_sms_pool {where} ORDER BY id', args)
            try:
                while batch := cursor.fetchmany(256):
                    yield ''.join(f"{row['phone']}|{row['sms_url']}\n" for row in batch)
            finally:
                cursor.close()
    return generate()


def delete_numbers(ids=None, *, clear=False):
    if clear is not True:
        if not isinstance(ids, list) or not 1 <= len(ids) <= 500 or any(
            type(value) is not int or not 1 <= value <= 2**63 - 1 for value in ids
        ):
            raise ValueError('请选择 1–500 个有效号码 ID')
    with _connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute("""INSERT INTO local_sms_pool_meta (id,high_watermark)
            VALUES (1,(SELECT COALESCE(MAX(id),0) FROM local_sms_pool))
            ON CONFLICT(id) DO UPDATE SET high_watermark=MAX(high_watermark,excluded.high_watermark)""")
        if clear is True:
            return conn.execute('DELETE FROM local_sms_pool').rowcount
        placeholders = ','.join('?' for _ in ids)
        return conn.execute(f'DELETE FROM local_sms_pool WHERE id IN ({placeholders})', ids).rowcount
