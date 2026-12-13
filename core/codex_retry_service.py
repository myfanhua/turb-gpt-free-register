# -*- coding: utf-8 -*-
"""Codex 授权补跑服务，供账号页和注册任务队列共同使用。"""
import ctypes
import logging
import threading
import time
import uuid
from pathlib import Path

from core import db

logger = logging.getLogger(__name__)

_LOG_DIR = Path(__file__).resolve().parent.parent / "注册日志"
_RETRYING: set[str] = set()
_RETRYING_LOCK = threading.Lock()
_STOP_REQUESTED: set[str] = set()
_RUNNING_THREADS: dict[str, int] = {}
_RESERVED_AT: dict[str, float] = {}
_RESERVATIONS: dict[str, str] = {}
_CONFIG_RELOAD_LOCK = threading.Lock()


class CodexRetryStopped(Exception):
    """用户手动停止 Codex 补跑。"""


def _thread_alive(thread_id: int | None) -> bool:
    if not thread_id:
        return False
    try:
        tid = int(thread_id)
    except Exception:
        return False
    return any(getattr(t, "ident", None) == tid and t.is_alive() for t in threading.enumerate())


def _clear_state_locked(key: str) -> None:
    _RETRYING.discard(key)
    _RUNNING_THREADS.pop(key, None)
    _RESERVED_AT.pop(key, None)
    _RESERVATIONS.pop(key, None)
    _STOP_REQUESTED.discard(key)


def log_path(email: str) -> Path:
    safe = email.replace("/", "_").replace("\\", "_").replace(":", "_")
    return _LOG_DIR / f"codex-retry-{safe}.log"


def reserve(email: str) -> str | None:
    """原子领取任务标识；排队本身有效，不能用旧数据库状态或等待时长判失效。"""
    key = (email or "").strip().lower()
    if not key:
        return None
    with _RETRYING_LOCK:
        if key in _RETRYING:
            return None
        token = uuid.uuid4().hex
        _STOP_REQUESTED.discard(key)
        _RETRYING.add(key)
        _RESERVATIONS[key] = token
        _RESERVED_AT[key] = time.time()
        return token


def release(email: str, reservation: str | None = None) -> bool:
    key = (email or "").strip().lower()
    with _RETRYING_LOCK:
        if reservation is not None and _RESERVATIONS.get(key) != reservation:
            return False
        owner = _RUNNING_THREADS.get(key)
        if owner and owner != threading.get_ident() and _thread_alive(owner):
            return False
        _clear_state_locked(key)
        return True


def reset_status(email: str, status: str, error=None) -> bool | None:
    """重置与撤销占位同锁完成；None 表示原线程仍未退出。"""
    key = email.strip().lower()
    with _RETRYING_LOCK:
        if _thread_alive(_RUNNING_THREADS.get(key)):
            return None
        if not db.update_account_codex_status(email, status, error):
            return False
        _clear_state_locked(key)
        return True


def fail_submission(email: str, reservation: str, error: str) -> None:
    """只清理本次尚未运行的任务，不能覆盖停止后新提交的任务。"""
    key = email.strip().lower()
    with _RETRYING_LOCK:
        if _RESERVATIONS.get(key) != reservation or key in _RUNNING_THREADS:
            return
        try:
            db.update_account_codex_status(email, "failed", error[:500])
        finally:
            _clear_state_locked(key)


def reload_settings() -> None:
    # 一个批次只加载一次；串行重载避免多个补跑线程同时重载相同模块。
    with _CONFIG_RELOAD_LOCK:
        try:
            import config as config_pkg
            config_pkg.reload_all()
        except Exception as exc:
            logger.warning("[Codex 补跑] 配置热加载失败，继续使用内存配置：%s: %s", type(exc).__name__, exc)


def _write_status(email: str, reservation: str, status: str, error=None) -> bool:
    key = email.strip().lower()
    with _RETRYING_LOCK:
        if _RESERVATIONS.get(key) != reservation:
            return False
        if key in _STOP_REQUESTED and status != "stopped":
            return False
        return db.update_account_codex_status(email, status, error)


def is_retrying(email: str) -> bool:
    with _RETRYING_LOCK:
        return (email or "").strip().lower() in _RETRYING


def is_stop_requested(email: str) -> bool:
    with _RETRYING_LOCK:
        return (email or "").strip().lower() in _STOP_REQUESTED


def check_stop_requested(email: str) -> None:
    if is_stop_requested(email):
        raise CodexRetryStopped("用户手动停止 Codex 补跑")


def _async_raise(thread_id: int, exc_type: type[BaseException]) -> bool:
    """向指定 Python 线程注入异常，用于尽快中断阻塞中的补跑流程。"""
    if not thread_id:
        return False
    res = ctypes.pythonapi.PyThreadState_SetAsyncExc(
        ctypes.c_long(thread_id),
        ctypes.py_object(exc_type),
    )
    if res == 0:
        return False
    if res != 1:
        ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_long(thread_id), None)
        return False
    return True


def request_stop(email: str, reservation: str | None = None) -> dict:
    """请求停止单个 Codex 补跑。运行中会注入停止异常；排队中会在启动前退出。"""
    key = (email or "").strip().lower()
    if not key:
        return {"ok": False, "error": "email 为空", "status": 400}
    with _RETRYING_LOCK:
        if reservation is not None and _RESERVATIONS.get(key) != reservation:
            return {"ok": False, "message": "任务占位已变更", "status": 409}
        thread_id = _RUNNING_THREADS.get(key)
        _STOP_REQUESTED.add(key)
        # 运行中的占位保留到 finally；排队中的任务立即使旧标识失效。
        injected = bool(thread_id and _thread_alive(thread_id)
                        and _async_raise(int(thread_id), CodexRetryStopped))
        db.update_account_codex_status(email, "stopped", "用户手动停止 Codex 补跑")
        if not _thread_alive(thread_id):
            _clear_state_locked(key)
    try:
        p = log_path(email)
        p.parent.mkdir(parents=True, exist_ok=True)
        from datetime import datetime as _dt
        with p.open("a", encoding="utf-8") as f:
            f.write(f"{_dt.now().strftime('%H:%M:%S')} [WARNING] [Codex 补跑] 用户手动停止，已发送停止信号 injected={injected}\n")
    except Exception:
        logger.exception("写入 Codex 停止日志失败")
    return {"ok": True, "message": "已发送停止信号", "state": "stopped", "running": bool(thread_id), "injected": injected}


def run_worker(
    email: str,
    *,
    batch_label: str | None = None,
    clear_log: bool = True,
    target_log_path: str | Path | None = None,
    reservation: str | None = None,
    reload_config: bool = True,
) -> dict:
    """执行本次 reservation 对应的补跑；旧 Future 不得接管或释放新任务。"""
    from core.registration_service import StopRequested

    fh: logging.FileHandler | None = None
    root_logger = logging.getLogger()
    result: dict = {"status": "failed", "ok": False, "message": "Codex 补跑未返回结果"}
    key = (email or "").strip().lower()
    started = False
    try:
        with _RETRYING_LOCK:
            if not reservation or _RESERVATIONS.get(key) != reservation or key in _RUNNING_THREADS:
                return {"status": "stopped", "ok": False, "message": "任务已取消或已由其他实例执行"}
            started = True
            _RUNNING_THREADS[key] = threading.get_ident()
            _RESERVED_AT[key] = time.time()
        check_stop_requested(email)

        from core.codex_oauth import run_codex_oauth

        # 批量排队后也可能刚被其他任务标记，执行前再检查一次。
        if batch_label and (db.get_account_by_email(email) or {}).get("codex_batch_excluded"):
            result = {"status": "skipped", "ok": False, "message": "账号已标记排除 Codex 批次，请先手动清除标记"}
            _write_status(email, reservation, "skipped", result["message"])
            return result

        path = Path(target_log_path) if target_log_path else log_path(email)
        path.parent.mkdir(parents=True, exist_ok=True)
        if clear_log:
            path.write_text("", encoding="utf-8")

        thread_name = threading.current_thread().name
        fh = logging.FileHandler(str(path), encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(message)s",
            datefmt="%H:%M:%S",
        ))
        fh.addFilter(lambda record: record.threadName == thread_name)
        root_logger.addHandler(fh)

        if reload_config:
            reload_settings()

        if batch_label:
            logger.info("[Codex 补跑] 批量任务：%s", batch_label)
        logger.info("[Codex 补跑] 开始：%s", email)
        logger.info("[Codex 补跑] 阶段说明：获取授权地址 → 登录邮箱 → 邮箱 OTP → 手机验证 → 捕获 callback → 提交/保存凭证")
        check_stop_requested(email)
        result = run_codex_oauth(email, force=True)
        check_stop_requested(email)
        logger.info(
            "[Codex 补跑] 结果：status=%s ok=%s file=%s callback=%s",
            result.get("status"), result.get("ok"), result.get("file_path"), result.get("callback_url"),
        )
        result_status = result.get("status", "failed")
        if result.get("ok"):
            if not _write_status(email, reservation, "success", None):
                raise CodexRetryStopped("任务已停止或已取消")
            logger.info("[Codex 补跑] %s 成功", email)
        elif result_status == "deactivated":
            if not _write_status(email, reservation, "deactivated", result.get("message")):
                raise CodexRetryStopped("任务已停止或已取消")
            logger.warning("[Codex 补跑] %s 账号已废: %s", email, result.get("message"))
        else:
            if not _write_status(email, reservation, result_status, result.get("message")):
                raise CodexRetryStopped("任务已停止或已取消")
            logger.warning("[Codex 补跑] %s 失败: %s", email, result.get("message"))
        return result
    except CodexRetryStopped as exc:
        result = {"status": "stopped", "ok": False, "message": str(exc) or "用户手动停止 Codex 补跑"}
        _write_status(email, reservation, "stopped", result["message"])
        logger.warning("[Codex 补跑] %s 已停止: %s", email, result["message"])
        return result
    except StopRequested:
        _write_status(email, reservation, "stopped", "用户手动停止")
        raise
    except Exception as exc:
        if is_stop_requested(email):
            result = {"status": "stopped", "ok": False, "message": "用户手动停止 Codex 补跑"}
            _write_status(email, reservation, "stopped", result["message"])
            logger.warning("[Codex 补跑] %s 已停止", email)
            return result
        result = {"status": "failed", "ok": False, "message": f"{type(exc).__name__}: {exc}"}
        _write_status(email, reservation, "failed", result["message"])
        logger.exception("[Codex 补跑] %s 异常", email)
        logger.error("[Codex 补跑] 已结束：异常失败")
        return result
    finally:
        if started:
            try:
                logger.info("[Codex 补跑] 结束：%s", email)
                if fh is not None:
                    root_logger.removeHandler(fh)
                    fh.close()
            finally:
                release(email, reservation)
