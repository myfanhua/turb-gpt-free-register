# -*- coding: utf-8 -*-
"""
注册任务服务层：
    - 线程池并发执行 run_registration
    - 每个任务在 SQLite registration_jobs 表里有一条记录
    - 每个任务的日志写到 data/logs/<job_uuid>.log，便于 Web UI 实时尾巴

使用：
    submit_registration(email_source="outlook", count=5)
    → 创建 5 个任务，丢入线程池，立即返回 [job_dict, ...]
"""
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from core import codex_retry_service, db

logger = logging.getLogger(__name__)

# 全局线程池，最大并发数（WebUI 每次提交时可按最新 workers 重建）
_DEFAULT_MAX_WORKERS = 4
_MIN_MAX_WORKERS = 1
_MAX_MAX_WORKERS = 16
_executor: ThreadPoolExecutor | None = None
_executor_workers = _DEFAULT_MAX_WORKERS
_executor_generation = 0
_retired_executors: list[ThreadPoolExecutor] = []
_executor_lock = threading.RLock()

_STOP_EVENTS: dict[int, threading.Event] = {}
_ACTIVE_JOBS: set[int] = set()
_STOP_LOCK = threading.Lock()
_THREAD_CTX = threading.local()


class StopRequested(RuntimeError):
    """用户手动停止注册任务。"""


def _activate_job(job_id: int) -> bool:
    """同一锁内完成数据库原子领取和运行实例登记，避免取消/停止的启动窗口。"""
    with _STOP_LOCK:
        if int(job_id) in _ACTIVE_JOBS:
            return False
        if not db.update_job(
            job_id, status='running', started_at=datetime.now().isoformat(timespec='seconds'),
            expected_statuses=('pending',),
        ):
            return False
        _THREAD_CTX.job_id = int(job_id)
        _STOP_EVENTS[int(job_id)] = threading.Event()
        _ACTIVE_JOBS.add(int(job_id))
    return True


def _deactivate_job(job_id: int) -> None:
    with _STOP_LOCK:
        _STOP_EVENTS.pop(int(job_id), None)
        _ACTIVE_JOBS.discard(int(job_id))
    try:
        delattr(_THREAD_CTX, "job_id")
    except Exception:
        pass


def _finish_active_job(job_id: int, *, status: str, **fields) -> str | None:
    """停止与终态提交竞争时保留停止；CAS不覆盖已结束/已取消的任务。"""
    with _STOP_LOCK:
        event = _STOP_EVENTS.get(int(job_id))
        if status == 'stopped' or (event is not None and event.is_set()):
            fields['error'] = '用户手动停止'
            return 'stopped' if db.update_job(job_id, status='stopped', expected_statuses=('running', 'stopping'), **fields) else None
        # 跨进程停止无法共享Event，先只允许running转终态；若stopping先提交则改落stopped。
        if db.update_job(job_id, status=status, expected_statuses=('running',), **fields):
            return status
        fields['error'] = '用户手动停止'
        return 'stopped' if db.update_job(job_id, status='stopped', expected_statuses=('stopping',), **fields) else None


def is_stop_requested(job_id: int | None = None) -> bool:
    if job_id is None:
        job_id = getattr(_THREAD_CTX, "job_id", None)
    if not job_id:
        return False
    with _STOP_LOCK:
        ev = _STOP_EVENTS.get(int(job_id))
        if ev and ev.is_set():
            return True
    job = db.get_job(int(job_id))
    return bool(job and job.get("status") in ("stopping", "stopped", "cancelled"))


def check_stop_requested() -> None:
    job_id = getattr(_THREAD_CTX, "job_id", None)
    if is_stop_requested(job_id):
        raise StopRequested(f"任务 #{job_id} 已被用户手动停止")


def _append_job_log(job_id: int, message: str) -> None:
    try:
        job = db.get_job(job_id)
        log_file = job.get("log_file") if job else None
        if not log_file:
            return
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%H:%M:%S")
        with Path(log_file).open("a", encoding="utf-8") as f:
            f.write(f"{ts} [WARNING] [manual-stop] {message}\n")
    except Exception:
        pass


def _random_display_name() -> str:
    """生成符合 OpenAI 限制的英文字母显示名。"""
    from core.name_samples import random_display_name

    return random_display_name()


def _prepare_registration_args() -> tuple[str | None, str, str]:
    """复用 CLI 的默认规则，为旧 Web 任务入口补齐注册参数。"""
    # 用模块属性读，支持 WebUI 热加载
    from config import register as _r, email as _e
    from core.profile_utils import generate_random_birthday

    email = str(getattr(_r, "REGISTER_EMAIL", "") or "").strip()
    name = str(getattr(_r, "REGISTER_NAME", "") or "").strip()
    # WebUI/配置里有时会把空值存成 "-"，这不是合法 OpenAI 显示名，按空处理并自动生成
    if name in {"-", "—", "无", "空", "none", "None", "null", "NULL"}:
        name = ""

    if not name:
        # 手动模式也自动生成显示名，减少配置负担
        name = _random_display_name()

    birthday = generate_random_birthday()

    # 自动邮箱不在准备阶段领取：浏览器驱动会等页面找到邮箱输入框后再领取，
    # 协议驱动则在 run_registration 即将开始认证时领取。这样页面打不开/找不到
    # 输入框时不会提前消耗邮箱订单或池中素材。
    if not email and not _e.USE_EMAIL_SERVICE:
        raise RuntimeError(
            "手动模式未配置邮箱。请在 WebUI 配置页设置 REGISTER_EMAIL，"
            "或开启 USE_EMAIL_SERVICE 并从邮箱池领取。"
        )

    return email, name, birthday


def _release_unconsumed_job_email(email: str | None, reason: str, *, context: dict | None = None) -> None:
    """任务失败兜底：只回收尚未生成账号、仍处于 used 的邮箱领取。"""
    if not email:
        return
    try:
        from core.email_provider import release_email_if_unconsumed

        release_email_if_unconsumed(email, note=f"任务未消耗，已自动回收: {reason[:180]}", **({"context": context} if context else {}))
    except Exception:
        logger.exception("[Service] 回收未消耗邮箱失败: %s", email)


def _is_final_session_access_token_timeout(error: object) -> bool:
    """
    识别注册最后一步已经返回 /api/auth/session 200 但没有 accessToken 的失败。
    这种邮箱后续继续注册通常会卡在同一状态，按要求直接停用邮箱池条目。
    """
    text = str(error or "")
    if not text:
        return False
    return (
        "等待 /api/auth/session accessToken 超时" in text
        and "WARNING_BANNER" in text
        and "'_http_status': 200" in text
    )


def _should_disable_failed_registration_email(error: object) -> bool:
    """需要直接停用邮箱的注册失败类型。"""
    text = str(error or "")
    if not text:
        return False
    return (
        _is_final_session_access_token_timeout(text)
        or "邮箱提交后进入登录密码页" in text
        or "auth.openai.com/log-in/password" in text
        or "/log-in/password" in text
    )


def _disable_job_email(email: str | None, reason: str, *, context: dict | None = None) -> bool:
    """把本次任务邮箱停用，避免后续再次领取。"""
    if not email:
        return False
    try:
        from core.email_provider import release_email

        source = release_email(email, status="disabled", note=f"自动停用: {reason[:180]}", **({"context": context} if context else {}))
        logger.warning("[Service] 已自动停用邮箱: source=%s email=%s reason=%s", source, email, reason[:220])
        return True
    except Exception:
        logger.exception("[Service] 自动停用邮箱失败: %s", email)
        return False


def _apply_registration_email_disposition(result) -> bool:
    """停用是终态处置；写回失败也不能再走 available 回收分支。"""
    if not isinstance(result, dict):
        return False
    plan = result.get("email_disposition")
    if not isinstance(plan, dict) or plan.get("source") != "generic_api" or plan.get("status") != "disabled":
        return False
    if plan.get("applied") is not True:
        try:
            from core.email_provider import release_email
            release_email(result.get("email") or "", status="disabled",
                          note="user/register 返回 HTTP 400 invalid_auth_step，自动停用", context=plan)
            plan["applied"] = True
        except Exception:
            logger.exception("[Service] 邮箱停用重试失败，保留隔离，不恢复 available")
    return True


def _normalize_workers(max_workers: int | None) -> int:
    if max_workers is None:
        return _DEFAULT_MAX_WORKERS
    try:
        value = int(max_workers)
    except (TypeError, ValueError):
        value = _DEFAULT_MAX_WORKERS
    return max(_MIN_MAX_WORKERS, min(_MAX_MAX_WORKERS, value))


def get_executor(max_workers: int | None = None) -> ThreadPoolExecutor:
    """返回注册线程池。

    旧逻辑只在首次创建线程池时使用 max_workers，后续 WebUI 改线程数再提交仍会复用
    上一次的池。这里改成：每次传入的 max_workers 和当前池不一致时，立即创建新池供
    新提交任务使用；旧池不接收新任务，但会继续把已经排队/运行的任务跑完。
    """
    global _executor, _executor_workers, _executor_generation
    requested_workers = _normalize_workers(max_workers) if max_workers is not None else _executor_workers
    with _executor_lock:
        if _executor is None or requested_workers != _executor_workers:
            old_executor = _executor
            if old_executor is not None:
                # 不取消旧池里已提交的任务，只是不再往旧池追加新任务。
                old_executor.shutdown(wait=False, cancel_futures=False)
                _retired_executors.append(old_executor)
                logger.info(
                    "[Service] 注册线程池 workers 从 %s 切换为 %s；旧池继续处理已排队任务",
                    _executor_workers,
                    requested_workers,
                )
            _executor_workers = requested_workers
            _executor_generation += 1
            _executor = ThreadPoolExecutor(
                max_workers=requested_workers,
                thread_name_prefix=f"reg-worker-{_executor_generation}",
            )
    return _executor


def get_executor_workers() -> int:
    """当前新提交注册任务会使用的线程数。"""
    with _executor_lock:
        return _executor_workers


def shutdown_executor(wait: bool = True) -> None:
    global _executor
    with _executor_lock:
        executors = []
        if _executor is not None:
            executors.append(_executor)
            _executor = None
        executors.extend(_retired_executors)
        _retired_executors.clear()
    for ex in executors:
        ex.shutdown(wait=wait, cancel_futures=False)


# ============================================================
# 单任务执行：日志重定向到任务专属文件
# ============================================================

class _JobLogContext:
    """让本线程的根 logger 多一个 FileHandler，结束后移除。"""

    def __init__(self, log_path: str):
        self.log_path = log_path
        self.handler: logging.FileHandler | None = None

    def __enter__(self):
        Path(self.log_path).parent.mkdir(parents=True, exist_ok=True)
        self.handler = logging.FileHandler(self.log_path, encoding="utf-8")
        self.handler.setLevel(logging.INFO)
        self.handler.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] [%(threadName)s] %(message)s",
            datefmt="%H:%M:%S",
        ))
        # 仅给本线程过滤 —— 用 thread name 做区分，避免污染其他任务的日志
        thread_name = threading.current_thread().name
        self.handler.addFilter(lambda r: r.threadName == thread_name)
        logging.getLogger().addHandler(self.handler)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.handler is not None:
            self.handler.close()
            logging.getLogger().removeHandler(self.handler)


def _run_one_job(job_id: int, log_file: str) -> None:
    """单任务入口（线程池里跑这个）。"""
    log_logger = logging.getLogger(__name__)
    if not _activate_job(job_id):
        log_logger.info("[Job %s] 任务不存在、已取消/结束或已被领取，跳过执行", job_id)
        return

    from core.email_provider import clear_acquired_email_context, get_acquired_email_context
    clear_acquired_email_context()
    email: str | None = None
    cleanup_options = {}
    disposition_handled = False
    resume = False
    try:
        with _JobLogContext(log_file):
            from main import run_registration
            log_logger.info(f"[Job {job_id}] 开始注册任务")
            job = db.get_job(job_id) or {}
            resume = job.get("job_type") == "registration_resume"
            if resume:
                account = db.get_account(int(job["account_id"]))
                if not account or account.get("email") != job.get("email"):
                    raise RuntimeError("原账号已删除或邮箱已变更，取消继续注册")
                if not db._matches_codex_status_filter(account, "password_registered"):
                    raise RuntimeError("账号注册阶段已变化，请刷新列表")
                from core.profile_utils import generate_random_birthday
                email, name, birthday = account["email"], _random_display_name(), generate_random_birthday()
                log_logger.info("[继续注册] 使用原邮箱及已保存凭证：%s", email)
            else:
                email, name, birthday = _prepare_registration_args()
            db.update_job(job_id, email=email)
            check_stop_requested()
            def _on_email_acquired(acquired_email: str) -> None:
                nonlocal email, cleanup_options
                email = str(acquired_email or "").strip() or None
                if email:
                    context = get_acquired_email_context(email)
                    cleanup_options = {"context": context} if context else {}
                    db.update_job(job_id, email=email)
                    log_logger.info(f"[Job {job_id}] 页面已找到邮箱输入框，已分配邮箱: {email}")

            result = run_registration(
                email=email,
                name=name,
                birthday=birthday,
                on_email_acquired=_on_email_acquired,
                **({"resume_registration": True} if resume else {}),
            )
            if isinstance(result, dict) and result.get("email_context"):
                cleanup_options = {"context": result["email_context"]}
            disposition_handled = _apply_registration_email_disposition(result)
            if is_stop_requested(job_id):
                if not disposition_handled:
                    _release_unconsumed_job_email(email, "用户手动停止", **cleanup_options)
                _finish_active_job(
                    job_id,
                    status="stopped",
                    network_traffic=(result or {}).get("network_traffic") if isinstance(result, dict) else None,
                    error="用户手动停止",
                    completed_at=datetime.now().isoformat(timespec="seconds"),
                )
                log_logger.warning(f"[Job {job_id}] 已按用户请求停止")
                return
            if isinstance(result, dict) and result.get("success"):
                finished = _finish_active_job(
                    job_id,
                    status="success",
                    email=result.get("email"),
                    account_id=result.get("account_id"),
                    network_traffic=result.get("network_traffic"),
                    completed_at=datetime.now().isoformat(timespec="seconds"),
                )
                if finished == 'success':
                    log_logger.info(f"[Job {job_id}] 成功: {result.get('email')}")
                elif finished == 'stopped':
                    log_logger.warning(f"[Job {job_id}] 收尾前收到停止信号，凭证保留，任务已停止")
            else:
                # 注意：失败也可能伴随 account_id（如 Codex 失败但账号已注册成功）
                err = (result or {}).get("error") if isinstance(result, dict) else "unknown"
                result_email = (result or {}).get("email") if isinstance(result, dict) else None
                _finish_active_job(
                    job_id,
                    status="failed",
                    email=result_email,
                    account_id=(result or {}).get("account_id") if isinstance(result, dict) else None,
                    network_traffic=(result or {}).get("network_traffic") if isinstance(result, dict) else None,
                    error=str(err)[:500],
                    completed_at=datetime.now().isoformat(timespec="seconds"),
                )
                email_to_handle = str(result_email or email or "").strip()
                if not disposition_handled:
                    if not resume and _should_disable_failed_registration_email(err):
                        _disable_job_email(email_to_handle, str(err), **cleanup_options)
                    else:
                        _release_unconsumed_job_email(email_to_handle, str(err), **cleanup_options)
                log_logger.error(f"[Job {job_id}] 失败: {err}")
    except StopRequested as exc:
        if not disposition_handled:
            _release_unconsumed_job_email(email, str(exc), **cleanup_options)
        log_logger.warning(f"[Job {job_id}] 已停止: {exc}")
        _finish_active_job(
            job_id,
            status="stopped",
            error="用户手动停止",
            completed_at=datetime.now().isoformat(timespec="seconds"),
        )
    except Exception as exc:
        err_text = f"{type(exc).__name__}: {exc}"
        if not disposition_handled:
            if not resume and _should_disable_failed_registration_email(err_text):
                _disable_job_email(email, err_text, **cleanup_options)
            else:
                _release_unconsumed_job_email(email, err_text, **cleanup_options)
        if is_stop_requested(job_id):
            log_logger.warning(f"[Job {job_id}] 停止中捕获异常，按停止处理: {type(exc).__name__}: {exc}")
            _finish_active_job(
                job_id,
                status="stopped",
                error="用户手动停止",
                completed_at=datetime.now().isoformat(timespec="seconds"),
            )
            return
        log_logger.exception(f"[Job {job_id}] 异常")
        _finish_active_job(
            job_id,
            status="failed",
            error=f"{type(exc).__name__}: {exc}"[:500],
            completed_at=datetime.now().isoformat(timespec="seconds"),
        )
    finally:
        clear_acquired_email_context()
        _deactivate_job(job_id)


def _run_codex_retry_job(job_id: int, log_file: str, email: str, account_id: int, reservation: str | None = None) -> None:
    """把 Codex 补跑作为标准任务执行，并复用任务状态、日志和停止入口。"""
    if not _activate_job(job_id):
        # 重复 Future 不得释放仍由运行实例持有的邮箱 reservation。
        current = db.get_job(job_id)
        if not current or current.get("status") not in ("running", "stopping"):
            codex_retry_service.release(email, reservation)
        return

    try:
        result = codex_retry_service.run_worker(
            email,
            clear_log=False,
            target_log_path=log_file,
            reservation=reservation,
        )
        now_iso = datetime.now().isoformat(timespec="seconds")
        if is_stop_requested(job_id) or result.get("status") == "stopped":
            _finish_active_job(job_id, status="stopped", email=email, account_id=account_id, error=str(result.get("message") or "用户手动停止")[:500], completed_at=now_iso)
        elif result.get("ok"):
            _finish_active_job(
                job_id,
                status="success",
                email=email,
                account_id=account_id,
                completed_at=now_iso,
            )
        else:
            _finish_active_job(
                job_id,
                status="failed",
                email=email,
                account_id=account_id,
                error=str(result.get("message") or "Codex 补跑失败")[:500],
                completed_at=now_iso,
            )
    except StopRequested:
        _finish_active_job(job_id, status="stopped",
                           completed_at=datetime.now().isoformat(timespec="seconds"))
        codex_retry_service.release(email, reservation)
    except Exception as exc:
        _finish_active_job(
            job_id,
            status="failed",
            error=f"{type(exc).__name__}: {exc}"[:500],
            completed_at=datetime.now().isoformat(timespec="seconds"),
        )
        codex_retry_service.release(email, reservation)
        logger.exception("[Job %s] Codex 补跑异常", job_id)
    finally:
        _deactivate_job(job_id)


# ============================================================
# 公共接口
# ============================================================

def submit_registration(count: int = 1, email_source: str | None = None, workers: int | None = None) -> list[dict]:
    """
    创建 N 个注册任务并提交到线程池。
    email_source 仅记录到 DB；实际邮箱来源固定为 Outlook 账号池。

    Returns:
        N 个新创建的 job dict
    """
    if email_source is None:
        from config import email as _email_cfg
        email_source = _email_cfg.EMAIL_SOURCE

    # 创建/切换线程池和提交本批任务必须整体串行化：否则另一请求在本批提交中途
    # 切换 workers 并 shutdown 旧池，会导致后续 submit 报 cannot schedule new futures after shutdown。
    with _executor_lock:
        executor = get_executor(max_workers=workers)
        effective_workers = get_executor_workers()
        jobs = db.create_jobs(count=count, email_source=email_source)
        for job in jobs:
            try:
                executor.submit(_run_one_job, job["id"], job["log_file"])
            except Exception as exc:
                db.update_job(
                    int(job["id"]),
                    status="failed", expected_statuses=("pending",),
                    error=f"队列提交失败：{type(exc).__name__}: {exc}"[:500],
                    completed_at=datetime.now().isoformat(timespec="seconds"),
                )
                logger.exception("[Service] 注册任务 #%s 提交线程池失败", job["id"])
        latest = {row['id']: row for row in db.get_jobs_by_ids([int(job['id']) for job in jobs])}
        jobs = [latest.get(job['id'], job) for job in jobs]
    logger.info(f"[Service] 已提交 {count} 个注册任务，源={email_source}，workers={effective_workers}")
    return jobs


def submit_registration_resume(account_id: int, workers: int | None = None,
                               source_job_id: int | None = None) -> dict:
    """续注册走正常任务队列/日志/停止控制，数据库按邮箱去重。"""
    try:
        job, created = db.create_registration_resume_job(account_id, source_job_id)
    except LookupError as exc:
        return {"ok": False, "error": str(exc), "status": 404}
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "status": 409}
    if created:
        try:
            with _executor_lock:
                get_executor(max_workers=workers).submit(_run_one_job, job['id'], job['log_file'])
        except Exception as exc:
            db.update_job(job['id'], status='failed', expected_statuses=('pending',),
                          error=f"队列提交失败：{type(exc).__name__}: {exc}"[:500],
                          completed_at=datetime.now().isoformat(timespec='seconds'))
            return {"ok": False, "error": "继续注册任务提交失败", "status": 500}
    return {"ok": True, "created": created, "reused": not created,
            "retry_action": "registration_resume", "job": job,
            "message": f"{'已创建继续注册任务' if created else '已有进行中的任务'} #{job['id']}，可到任务列表查看日志"}


def submit_registration_resume_bulk(account_ids, workers=1) -> dict:
    """逐账号续注册，单项失败不影响其他账号；复用单项入口的原子去重。"""
    if not isinstance(account_ids, list) or not account_ids or len(account_ids) > 500:
        return {"ok": False, "status": 400, "error": "account_ids 必须是非空数组，单次最多 500 个账号"}
    try:
        if isinstance(workers, bool) or str(int(workers)) != str(workers).strip() or not 1 <= int(workers) <= 16:
            raise ValueError
        workers = int(workers)
    except (TypeError, ValueError, OverflowError):
        return {"ok": False, "status": 400, "error": "workers 必须是 1-16 的整数"}
    created, reused, skipped, failed = [], [], [], []
    seen = set()
    for raw in account_ids:
        try:
            if isinstance(raw, bool) or str(int(raw)) != str(raw).strip() or int(raw) <= 0:
                raise ValueError
            account_id = int(raw)
        except (TypeError, ValueError, OverflowError):
            skipped.append({"id": raw, "reason": "ID 非法"})
            continue
        if account_id in seen:
            continue
        seen.add(account_id)
        try:
            result = submit_registration_resume(account_id, workers=workers)
        except Exception:
            logger.exception("[继续注册] 批量提交账号 #%s 失败", account_id)
            failed.append({"id": account_id, "reason": "任务提交异常"})
            continue
        if result.get("ok"):
            item = {"id": account_id, "job_id": result['job']['id'], "email": result['job'].get('email')}
            (created if result.get('created') else reused).append(item)
        else:
            target = failed if result.get('status', 500) >= 500 else skipped
            target.append({"id": account_id, "reason": result.get('error') or '提交失败'})
    return {"ok": True, "workers": workers,
            "created": created, "created_count": len(created),
            "reused": reused, "reused_count": len(reused),
            "skipped": skipped, "skipped_count": len(skipped),
            "failed": failed, "failed_count": len(failed),
            "message": f"继续注册：新建 {len(created)} 个，已有任务 {len(reused)} 个，跳过 {len(skipped)} 个，失败 {len(failed)} 个"}


def _account_for_job(job: dict) -> dict | None:
    account_id = job.get("account_id")
    if account_id is not None:
        try:
            account = db.get_account(int(account_id))
            if account is not None:
                return account
        except (TypeError, ValueError):
            pass
    email = str(job.get("email") or "").strip()
    return db.get_account_by_email(email) if email else None


def get_retry_info(job: dict, *, context: dict | None = None) -> dict:
    """返回给 API/UI 的重试能力描述，不依赖前端猜测错误阶段。"""
    status = str(job.get("status") or "")
    info = {
        "retryable": False,
        "retry_action": None,
        "retry_label": None,
        "retry_reason": None,
        "display_status": status,
    }
    if status not in ("failed", "stopped", "cancelled"):
        return info

    successful_retry = (context.get('successful_retry') if context is not None
                        else db.get_successful_retry_for_job(int(job.get("id") or 0)))
    if successful_retry is not None:
        info["retry_reason"] = f"后续重试任务 #{successful_retry.get('id')} 已成功"
        info["successful_retry_job_id"] = successful_retry.get("id")
        return info

    account = context.get('account') if context is not None else _account_for_job(job)
    if account and db._matches_codex_status_filter(account, "password_registered"):
        if account.get("live_check_status") == "deactivated":
            info["retry_reason"] = "账号已废号，不能继续注册"
        else:
            info.update(retryable=True, retry_action="registration_resume", retry_label="继续注册")
        return info
    if account and job.get("account_id") is not None and status in ("failed", "stopped"):
        info["display_status"] = "success" if (account.get("codex_status") or "") == "success" else "partial_success"

    if account:
        codex_status = str(account.get("codex_status") or "")
        if codex_status == "deactivated":
            info["retry_reason"] = "账号已废号，不能补跑 Codex"
            return info
        if codex_status == "success":
            info["retry_reason"] = "账号和 Codex 授权均已完成"
            return info
        info.update({
            "retryable": True,
            "retry_action": "codex",
            "retry_label": "补跑 Codex",
        })
        return info

    info.update({
        "retryable": True,
        "retry_action": "registration",
        "retry_label": "重试",
    })
    return info


def enrich_jobs_retry_info(jobs: list[dict]) -> None:
    contexts = db.get_job_retry_context(jobs)
    for job in jobs:
        job.update(get_retry_info(job, context=contexts.get(int(job['id']), {})))


def retry_job(job_id: int, workers: int | None = None) -> dict:
    """智能重试：半成品用原邮箱续注册，完整账号补跑 Codex，其余重新注册。"""
    source = db.get_job(job_id)
    if source is None:
        return {"ok": False, "error": "任务不存在", "status": 404}

    retry_info = get_retry_info(source)
    if not retry_info["retryable"]:
        reason = retry_info.get("retry_reason") or f"当前状态不支持重试：{source.get('status')}"
        return {"ok": False, "error": reason, "status": 409}

    action = str(retry_info["retry_action"])
    account = _account_for_job(source)
    if action == "registration_resume":
        return submit_registration_resume(int(account["id"]), workers=workers, source_job_id=job_id)
    email = str((account or {}).get("email") or source.get("email") or "").strip()
    account_id = int(account["id"]) if account and account.get("id") is not None else None
    reserved_codex = None
    if action == "codex":
        if not email or account_id is None:
            return {"ok": False, "error": "已注册账号信息不完整，无法补跑 Codex", "status": 409}
        reserved_codex = codex_retry_service.reserve(email)
        if not reserved_codex:
            return {"ok": False, "error": "该账号正在补跑 Codex，请稍候", "status": 409}

    try:
        job, created = db.create_retry_job(
            int(job_id),
            job_type="codex_retry" if action == "codex" else "registration",
            email_source=str(source.get("email_source") or "outlook"),
            email=email if action == "codex" else None,
            account_id=account_id if action == "codex" else None,
        )
    except LookupError as exc:
        if reserved_codex:
            codex_retry_service.release(email, reserved_codex)
        return {"ok": False, "error": str(exc), "status": 404}
    except ValueError as exc:
        if reserved_codex:
            codex_retry_service.release(email, reserved_codex)
        return {"ok": False, "error": str(exc), "status": 409}

    except Exception as exc:
        if reserved_codex:
            codex_retry_service.release(email, reserved_codex)
        logger.exception("[Service] 创建重试任务失败")
        return {"ok": False, "error": "创建重试任务失败，请重试", "status": 500}

    if not created:
        if reserved_codex:
            codex_retry_service.release(email, reserved_codex)
        return {
            "ok": True,
            "created": False,
            "reused": True,
            "message": f"已有重试任务 #{job['id']} 在排队或运行中",
            "source_job_id": int(job_id),
            "retry_action": action,
            "job": job,
        }

    try:
        if action == "codex":
            if not codex_retry_service._write_status(email, reserved_codex, "retrying"):
                raise RuntimeError("任务已取消或账号已删除")
        with _executor_lock:
            executor = get_executor(max_workers=workers)
            if action == "codex":
                executor.submit(_run_codex_retry_job, job["id"], job["log_file"], email, int(account_id), reserved_codex)
            else:
                executor.submit(_run_one_job, job["id"], job["log_file"])
    except Exception as exc:
        if reserved_codex:
            try:
                codex_retry_service.fail_submission(email, reserved_codex, f"队列提交失败：{type(exc).__name__}: {exc}")
            except Exception:
                logger.exception("[Service] 补跑提交失败状态写回失败")
        db.update_job(
            int(job["id"]),
            status="failed", expected_statuses=("pending",),
            error=f"队列提交失败：{type(exc).__name__}: {exc}"[:500],
            completed_at=datetime.now().isoformat(timespec="seconds"),
        )
        logger.exception("[Service] 重试任务 #%s 提交线程池失败", job["id"])
        return {"ok": False, "error": "重试任务创建成功，但提交执行失败", "status": 500, "job": db.get_job(int(job["id"]))}

    return {
        "ok": True,
        "created": True,
        "reused": False,
        "message": f"已创建重试任务 #{job['id']}（{'Codex 补跑' if action == 'codex' else '完整注册'}）",
        "source_job_id": int(job_id),
        "retry_action": action,
        "job": job,
    }


def cancel_pending_jobs() -> int:
    """
    把所有 status=pending 的任务批量改成 cancelled，避免它们被执行。
    已经在 running 的任务不动（线程池中无法中途打断）。
    返回成功取消的数量。

    worker 启动时仅能原子领取 pending 任务，已取消任务不会继续执行。
    """
    cancelled = db.cancel_pending_registration_jobs()
    logger.info(f"[Service] 已取消 {cancelled} 个排队任务")
    return cancelled


def request_stop_job(job_id: int) -> dict:
    """手动停止单个注册任务。pending 直接取消；running 设置停止标记，运行线程会在检查点退出。"""
    job = db.get_job(job_id)
    if not job:
        return {"ok": False, "error": "任务不存在", "status": 404}
    status = job.get("status")
    now_iso = datetime.now().isoformat(timespec="seconds")
    if status == "pending":
        if not db.update_job(job_id, status="cancelled", completed_at=now_iso,
                             error="用户手动停止/取消排队", expected_statuses=("pending",)):
            return request_stop_job(job_id)
        _append_job_log(job_id, "用户手动停止：任务尚未运行，已取消排队。")
        return {"ok": True, "message": "排队任务已取消", "job_id": job_id, "state": "cancelled"}
    if status in ("success", "failed", "cancelled", "stopped"):
        return {"ok": True, "message": f"任务已结束：{status}", "job_id": job_id, "state": status}
    if status in ("running", "stopping"):
        with _STOP_LOCK:
            active = int(job_id) in _ACTIVE_JOBS
            ev = _STOP_EVENTS.get(int(job_id)) if active else None
            if ev is not None:
                ev.set()
        if not active or ev is None:
            # Web 服务重启、线程异常退出、历史残留 stopping，或之前手动停止时只创建了 stop event
            # 但没有真实线程实例：直接落为 stopped，避免永远卡在“停止中”。
            with _STOP_LOCK:
                _STOP_EVENTS.pop(int(job_id), None)
                _ACTIVE_JOBS.discard(int(job_id))
            if not db.update_job(
                job_id, status="stopped", completed_at=now_iso,
                error="用户手动停止（任务实例不存在）", expected_statuses=("running", "stopping"),
            ):
                return request_stop_job(job_id)
            _release_unconsumed_job_email(
                str(job.get("email") or "").strip() or None,
                "任务实例不存在，确认未继续执行",
            )
            _append_job_log(job_id, "用户手动停止：未找到运行中的任务实例，已直接标记为已停止。")
            logger.warning("[Service] 用户停止任务 #%s：任务实例不存在，已直接标记 stopped", job_id)
            return {"ok": True, "message": "任务实例不存在，已直接标记为已停止", "job_id": job_id, "state": "stopped"}
        if not db.update_job(job_id, status="stopping", error="用户手动停止中",
                             expected_statuses=("running", "stopping")):
            return request_stop_job(job_id)
        _append_job_log(job_id, "用户手动停止：已发送停止信号，任务会在当前步骤检查点退出。")
        logger.warning("[Service] 用户请求停止任务 #%s", job_id)
        return {"ok": True, "message": "已发送停止信号", "job_id": job_id, "state": "stopping"}
    return {"ok": False, "error": f"当前状态不支持停止：{status}", "status": 409}


def read_job_log(job_id: int, max_bytes: int = 50_000) -> str:
    """读取任务日志文件最后 max_bytes 字节，给 Web UI 显示。"""
    job = db.get_job(job_id)
    if not job or not job.get("log_file"):
        return ""
    p = Path(job["log_file"])
    if not p.exists():
        return ""
    size = p.stat().st_size
    with p.open("rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
        data = f.read()
    return data.decode("utf-8", errors="replace")
