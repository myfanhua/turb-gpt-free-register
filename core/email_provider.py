# -*- coding: utf-8 -*-
"""
邮箱来源调度层。

EMAIL_SOURCE 支持单个或多个来源：
    "outlook"
    "cloudflare_domain"   # 自有域名 + QQ IMAP
    "cloudflare"          # Cloudflare Worker 临时邮箱
    "generic_api"
    "imap"
    "gptmail"
    "mailnest"
    "cloudmail"
    "remail"
    "mailcode"           # 域名邮箱 MailCode
    "xigua"
    "outlook,generic_api,mailnest,cloudmail,remail"   # 按顺序兜底
    ["outlook", "generic_api", "mailnest", "cloudmail", "remail", "xigua"]  # 也兼容列表写法
"""
import logging
import json
import threading
from typing import Iterable

logger = logging.getLogger(__name__)

_VALID_SOURCES = ("outlook", "generic_api", "imap", "cloudflare_domain", "cloudflare", "gptmail", "mailnest", "cloudmail", "remail", "xigua", "mailcode")

_CLAIM_CONTEXT = threading.local()


def get_acquired_email_context(email: str, context: dict | None = None) -> dict:
    value = context if context is not None else getattr(_CLAIM_CONTEXT, "value", None)
    if (isinstance(value, dict) and str(value.get("email") or "").lower() == str(email or "").lower()
            and value.get("source") in _VALID_SOURCES):
        return dict(value)
    if context is not None:
        raise ValueError("邮箱领取上下文与目标邮箱不匹配")
    return {}


def clear_acquired_email_context(email: str | None = None) -> None:
    if email is None or get_acquired_email_context(email):
        _CLAIM_CONTEXT.value = None


def _remember_acquired_email(email: str, source: str, *, pool_id=None, claim_token=None) -> None:
    previous = get_acquired_email_context(email)
    value = {"email": email, "source": source}
    if source == "generic_api":
        pool_id = pool_id if isinstance(pool_id, int) else previous.get("pool_id")
        claim_token = claim_token if isinstance(claim_token, str) else previous.get("claim_token")
        if pool_id is not None:
            value["pool_id"] = pool_id
        if claim_token:
            value["claim_token"] = claim_token
    _CLAIM_CONTEXT.value = value



def get_saved_email_context_metadata(email: str, source: str) -> dict:
    """读取账号专属取件凭证；来源和邮箱必须匹配，不从当前全局来源猜测。"""
    from core import db
    row = db.get_account_by_email(email) or {}
    saved_source = _normalize_explicit_email_source(row.get("email_source"))
    if saved_source and saved_source != source:
        return {}
    raw = row.get("extra_json")
    try:
        extra = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return {}
    metadata = extra.get("email_service") if isinstance(extra, dict) else None
    if not isinstance(metadata, dict) or metadata.get("source") != source:
        return {}
    saved_email = metadata.get("email")
    if not isinstance(saved_email, str) or saved_email.strip().casefold() != str(email).strip().casefold():
        return {}
    return dict(metadata)


def get_email_context_metadata(email: str, source: str | None) -> dict:
    """仅保存无法由邮箱地址+全局配置或已有持久化池恢复的专属凭证。

    不触发领取/购买/远端查询，也不复制全局 API Key。供所有注册驱动及检查点共用。
    """
    source = _normalize_explicit_email_source(source)
    if source not in ("cloudflare", "remail", "xigua"):
        return {}
    try:
        if source == "cloudflare":
            from core.cf_temp_mail_client import get_account_context_metadata
        elif source == "xigua":
            from core.xigua_client import get_account_context_metadata
        else:
            from core.remail_client import get_account_context_metadata
        return get_account_context_metadata(email) or get_saved_email_context_metadata(email, source)
    except Exception as exc:
        # 不能把 JWT/service token 或供应商完整响应放入日志。
        logger.warning("[EmailProvider] 读取邮箱恢复材料失败 source=%s error_type=%s", source, type(exc).__name__)
        return {}


def parse_email_sources(value=None) -> list[str]:
    """把 EMAIL_SOURCE 解析为有序来源列表，去重并过滤空值。"""
    if value is None:
        from config import email as _email_cfg
        value = _email_cfg.EMAIL_SOURCE
    if isinstance(value, str):
        raw = value.replace(";", ",").replace("|", ",").split(",")
    elif isinstance(value, Iterable):
        raw = list(value)
    else:
        raw = [value]

    out: list[str] = []
    for item in raw:
        s = str(item or "").strip().strip('"\'')
        if not s:
            continue
        if s not in _VALID_SOURCES:
            logger.warning(f"[EmailProvider] 未知邮箱来源 {s!r}，已忽略")
            continue
        if s not in out:
            out.append(s)
    return out or ["outlook"]


def _pick_from_source(source: str) -> str:
    from core.task_control import check_stop_requested
    check_stop_requested()
    if source == "gptmail":
        from core.gptmail_client import pick_account
        return pick_account().email
    if source == "cloudflare":
        from core.cf_temp_mail_client import pick_account
        return pick_account().email
    if source == "cloudflare_domain":
        from core.qqmail_client import pick_domain_email
        return pick_domain_email()
    if source == "generic_api":
        from core.generic_api_mail_client import pick_account
        account = pick_account()
        _remember_acquired_email(account.email, source, pool_id=getattr(account, "pool_id", None), claim_token=getattr(account, "claim_token", None))
        return account.email
    if source == "imap":
        from core.imap_mail_client import pick_account
        return pick_account().email
    if source == "mailnest":
        from core.mailnest_client import pick_account
        return pick_account().email
    if source == "cloudmail":
        from core.cloudmail_client import pick_account
        return pick_account().email
    if source == "remail":
        from core.remail_client import pick_account
        return pick_account().email
    if source == "mailcode":
        from core.mailcode_client import pick_account
        return pick_account().email
    if source == "xigua":
        from core.xigua_client import pick_account
        return pick_account().email
    from core.outlook_client import pick_account
    return pick_account().email


def acquire_email() -> str:
    """根据 EMAIL_SOURCE 领取一个用于注册的邮箱地址；多个来源时按顺序兜底。"""
    from core.registration_service import StopRequested
    sources = parse_email_sources()
    last_exc: Exception | None = None
    for source in sources:
        try:
            clear_acquired_email_context()
            email = _pick_from_source(source)
            _remember_acquired_email(email, source)
            logger.info(f"[EmailProvider] 使用邮箱来源: {source}, email={email}")
            return email
        except StopRequested:
            raise
        except Exception as exc:
            last_exc = exc
            logger.warning(f"[EmailProvider] 来源 {source} 领取邮箱失败: {type(exc).__name__}: {exc}")
            continue
    raise RuntimeError(f"所有邮箱来源均领取失败: {sources}; last={last_exc}")


def acquire_email_from_source(source: str) -> str:
    """从调用方指定的单一来源领取邮箱，不受 EMAIL_SOURCE 兜底顺序影响。"""
    source = str(source or "").strip().lower()
    if source not in _VALID_SOURCES:
        raise ValueError(f"不支持的邮箱来源: {source}")
    clear_acquired_email_context()
    email = _pick_from_source(source)
    _remember_acquired_email(email, source)
    logger.info("[EmailProvider] 指定来源领取邮箱: source=%s, email=%s", source, email)
    return email


def acquire_email_after_input(email: str | None = None) -> str:
    """在浏览器已找到邮箱输入框后领取邮箱。

    浏览器驱动把“找到输入框”和“领取邮箱”拆成两个阶段，避免页面加载、风控
    或入口识别失败时提前消耗邮箱。传入已有邮箱时不重复领取，兼容固定邮箱模式。
    """
    current = str(email or "").strip()
    if current:
        return current

    from config import email as _email_cfg

    if not bool(getattr(_email_cfg, "USE_EMAIL_SERVICE", False)):
        raise RuntimeError("页面已找到邮箱输入框，但自动取邮箱未启用且未配置 REGISTER_EMAIL")
    allocated = str(acquire_email() or "").strip()
    if not allocated:
        raise RuntimeError("邮箱服务返回了空邮箱地址")
    logger.info("[EmailProvider] 已找到邮箱输入框，开始分配邮箱: %s", allocated)
    return allocated


def resolve_email_source(email: str) -> str:
    """优先使用本次领取绑定；未领取时按已注册账号和邮箱池解析。"""
    acquired = get_acquired_email_context(email)
    if acquired:
        return acquired["source"]
    # 已注册账号的 email_source 是注册时的最终来源。必须先读它，不能因为
    # 当前进程里恰好残留了其它邮箱池上下文，或邮箱池顺序发生变化，就把同一
    # 地址误判到另一个服务商。
    registered_source = _registered_email_source(email)
    if registered_source:
        return registered_source

    from core.gptmail_client import get_account_context as get_gptmail_context
    if get_gptmail_context(email):
        return "gptmail"
    from core.cf_temp_mail_client import get_account_context as get_cf_context
    if get_cf_context(email):
        return "cloudflare"
    from core.mailnest_client import get_account_context as get_mailnest_context
    if get_mailnest_context(email):
        return "mailnest"
    from core.cloudmail_client import get_account_context as get_cloudmail_context
    if get_cloudmail_context(email):
        return "cloudmail"
    from core.remail_client import get_account_context as get_remail_context
    if get_remail_context(email):
        return "remail"
    from core.mailcode_client import get_account_context as get_mailcode_context
    if get_mailcode_context(email):
        return "mailcode"
    from core.xigua_client import get_account_context as get_xigua_context
    if get_xigua_context(email):
        return "xigua"

    from core import db
    if db.get_imap_email_by_email(email):
        return "imap"
    if db.get_generic_api_email_by_email(email):
        return "generic_api"
    if db.get_outlook_by_email(email):
        return "outlook"
    if db._find_domain_email(db._load_domain_pool(), email):  # 内部轻量查询，仅本项目使用
        return "cloudflare_domain"
    # 兜底：如果域名匹配 EMAIL_DOMAIN，则按域名邮箱处理
    try:
        from config import email as _email_cfg
        domain = (_email_cfg.EMAIL_DOMAIN or "").lower().strip()
        if domain and domain != "-" and email.lower().endswith("@" + domain):
            return "cloudflare_domain"
    except Exception:
        pass
    return parse_email_sources()[0]


def _normalize_explicit_email_source(value: str | None) -> str | None:
    """规范化调用方明确指定的邮箱来源。

    已注册账号的 ``email_source`` 是注册时落库的单一来源，查活时应优先使用
    这个值，而不是重新根据当前进程的临时邮箱上下文或全局 EMAIL_SOURCE 猜测。
    这里也兼容历史数据里偶尔保存的逗号/分号分隔值，取其中第一个有效来源。
    """
    if value is None:
        return None
    raw = str(value or "").strip()
    if not raw:
        return None
    for item in raw.replace(";", ",").replace("|", ",").split(","):
        source = str(item or "").strip().strip("\"'").lower()
        if source in _VALID_SOURCES:
            return source
    return None


def _registered_email_source(email: str) -> str | None:
    """读取已注册账号落库的邮箱来源。"""
    try:
        from core import db

        account = db.get_account_by_email(email)
    except Exception:
        return None
    return _normalize_explicit_email_source((account or {}).get("email_source"))


def wait_for_otp(
    email: str,
    after_ts: float,
    max_wait: int | None = None,
    poll_interval: int | None = None,
    settle_seconds: int | None = None,
    email_source: str | None = None,
    force_service: bool = False,
) -> str:
    """等待并返回该邮箱最新的 ChatGPT OTP（6 位数字字符串）。

    USE_EMAIL_SERVICE=False 时走手动验证码通道（WebUI 提交 / CLI 输入），
    不再强制要求 Outlook clientId/refreshToken。
    """
    try:
        from config import email as _email_cfg
        use_service = bool(getattr(_email_cfg, "USE_EMAIL_SERVICE", True))
    except Exception:
        use_service = True

    if not use_service and not force_service:
        from core.manual_otp import wait_for_manual_otp
        from config import email as _email_cfg
        timeout = int(max_wait if max_wait is not None else (getattr(_email_cfg, "OTP_MAX_WAIT", 180) or 180))
        job_id = None
        try:
            from core import registration_service as svc
            job_id = getattr(svc._THREAD_CTX, "job_id", None)
        except Exception:
            job_id = None
        return wait_for_manual_otp(email, timeout=timeout, job_id=job_id)

    extra_kwargs = {}
    if max_wait is not None:
        extra_kwargs["max_wait"] = max_wait
    if poll_interval is not None:
        extra_kwargs["poll_interval"] = poll_interval
    if settle_seconds is not None:
        extra_kwargs["settle_seconds"] = settle_seconds

    # 查活等已注册账号会传入注册时保存的来源；即使调用方没有显式传入，
    # 这里也先读取账号落库来源，再按当前进程上下文/邮箱池/全局配置兜底。
    source = (
        _normalize_explicit_email_source(email_source)
        or _registered_email_source(email)
        or resolve_email_source(email)
    )
    if source == "gptmail":
        from core.gptmail_client import fetch_latest_otp
        return fetch_latest_otp(email, after_ts=after_ts, **extra_kwargs)
    if source == "cloudflare":
        from core.cf_temp_mail_client import fetch_latest_otp
        return fetch_latest_otp(email, after_ts=after_ts, **extra_kwargs)
    if source == "cloudflare_domain":
        from core.qqmail_client import fetch_latest_otp
        return fetch_latest_otp(email, after_ts=after_ts, **extra_kwargs)
    if source == "generic_api":
        from core.generic_api_mail_client import fetch_latest_otp
        return fetch_latest_otp(email, after_ts=after_ts, **extra_kwargs)
    if source == "imap":
        from core.imap_mail_client import fetch_latest_otp
        return fetch_latest_otp(email, after_ts=after_ts, **extra_kwargs)
    if source == "mailnest":
        from core.mailnest_client import fetch_latest_otp
        return fetch_latest_otp(email, after_ts=after_ts, **extra_kwargs)
    if source == "cloudmail":
        from core.cloudmail_client import fetch_latest_otp
        return fetch_latest_otp(email, after_ts=after_ts, **extra_kwargs)
    if source == "remail":
        from core.remail_client import fetch_latest_otp
        return fetch_latest_otp(email, after_ts=after_ts, **extra_kwargs)
    if source == "mailcode":
        from core.mailcode_client import fetch_latest_otp
        return fetch_latest_otp(email, after_ts=after_ts, **extra_kwargs)
    if source == "xigua":
        from core.xigua_client import fetch_latest_otp
        return fetch_latest_otp(email, after_ts=after_ts, **extra_kwargs)
    from core.outlook_client import fetch_latest_otp
    return fetch_latest_otp(email, after_ts=after_ts, **extra_kwargs)


def email_material_line(email: str, source: str | None = None) -> str:
    """返回账号换绑后应保存的邮箱素材行。"""
    source = _normalize_explicit_email_source(source) or resolve_email_source(email)
    from core import db
    row = None
    if source == "outlook":
        row = db.get_outlook_by_email(email)
    elif source == "generic_api":
        row = db.get_generic_api_email_by_email(email)
    elif source == "imap":
        row = db.get_imap_email_by_email(email)
    if row:
        return str(row.get("copy_line") or email)
    return str(email or "")


def release_email(email: str, status: str = "available", note: str | None = None, *, context: dict | None = None) -> str:
    """按邮箱实际来源回收状态，返回来源名。"""
    acquired = get_acquired_email_context(email, context)
    source = acquired.get("source") or resolve_email_source(email)
    if source == "gptmail":
        from core.gptmail_client import release_account
        release_account(email, status=status, note=note)
    elif source == "cloudflare":
        from core.cf_temp_mail_client import release_account
        release_account(email, status=status, note=note)
    elif source == "cloudflare_domain":
        from core.qqmail_client import release_domain_email
        release_domain_email(email, status=status, note=note)
    elif source == "generic_api":
        from core.generic_api_mail_client import release_account
        changed = release_account(email, status=status, note=note,
                                  pool_id=acquired.get("pool_id"), claim_token=acquired.get("claim_token"))
        if acquired and not changed:
            raise LookupError("通用 API 邮箱领取记录已删除或已被新任务领取，不修改其他记录")
    elif source == "imap":
        from core.imap_mail_client import release_account
        release_account(email, status=status, note=note)
    elif source == "mailnest":
        from core.mailnest_client import release_account
        release_account(email, status=status, note=note)
    elif source == "cloudmail":
        from core.cloudmail_client import release_account
        release_account(email, status=status, note=note)
    elif source == "remail":
        from core.remail_client import release_account
        release_account(email, status=status, note=note)
    elif source == "mailcode":
        from core.mailcode_client import release_account
        release_account(email, status=status, note=note)
    elif source == "xigua":
        from core.xigua_client import release_account
        release_account(email, status=status, note=note)
    else:
        from core.outlook_client import release_account
        release_account(email, status=status, note=note)
    clear_acquired_email_context(email)
    return source


def release_email_if_unconsumed(email: str, note: str | None = None, *, context: dict | None = None) -> bool:
    """回收仍停留在 used 的任务领取，且绝不覆盖已注册/已判废状态。"""
    if not (email or "").strip():
        return False

    acquired = get_acquired_email_context(email, context)
    source = acquired.get("source") or resolve_email_source(email)
    from core import db

    if source == "outlook":
        changed = db.release_unconsumed_outlook(email, note=note)
    elif source == "generic_api":
        changed = db.release_unconsumed_generic_api_email(email, note=note,
                                                         pool_id=acquired.get("pool_id"), claim_token=acquired.get("claim_token"))
    elif source == "imap":
        changed = db.release_unconsumed_imap_email(email, note=note)
    elif source == "cloudflare_domain":
        changed = db.release_unconsumed_domain_email(email, note=note)
    else:
        # 临时邮箱不重新进入本地池，只清理进程上下文；已有本地账号时保留上下文。
        if db.get_account_by_email(email) is not None:
            return False
        release_email(email, status="available", note=note, **({"context": acquired} if acquired else {}))
        changed = True

    if changed:
        logger.info("[EmailProvider] 已回收未消耗邮箱: source=%s, email=%s", source, email)
    return changed
