# -*- coding: utf-8 -*-
"""
OpenAI Auth 模块
处理 auth.openai.com 域名下的注册请求（步骤4-5、7-8、10、12）
以及 sentinel.openai.com 的 sentinel token 请求（步骤6、9、11）
"""
import json
import logging
import math
import random
import secrets
import time
from urllib.parse import urlparse
from pathlib import Path

from config import openai_protocol as _protocol_cfg
from core.session import BrowserSession
from core.sentinel import (
    build_sentinel_request_body,
)
from core.sentinel_runner import generate_sentinel_token, generate_sentinel_requirements
from core.sentinel_sdk import resolve_sentinel_sdk, sentinel_sdk_version

logger = logging.getLogger(__name__)


def _rotate_document_navigation_id(session: BrowserSession) -> None:
    rotate = getattr(session, "rotate_document_navigation_id", None)
    if callable(rotate):
        rotate()


def _auth_page_url(value: str) -> str:
    from core.protocol_registration import normalize_auth_url
    url = normalize_auth_url(value)
    if urlparse(url).hostname != "auth.openai.com":
        raise RuntimeError("认证页面未指向 Auth 域名")
    return url


class EmailOtpInvalidError(RuntimeError):
    """邮箱验证码无效/过期，可重新发送后重试。"""


class RegistrationInvalidAuthStepError(RuntimeError):
    """user/register 明确返回 HTTP 400 invalid_auth_step。"""


class AccountUnusableError(Exception):
    """
    邮箱对应的 OpenAI 账号已废（删除/停用/封禁），再试也是同样结果。

    与普通网络/风控错误区分：这类错误意味着这个邮箱素材本身不可用，
    上层应把邮箱标成 failed 直接剔除，而不是放回 available 反复重试。

    携带 error_code 便于日志与排查（如 account_deactivated）。
    """

    def __init__(self, message: str, error_code: str = ""):
        super().__init__(message)
        self.error_code = error_code


# 远端返回这些 error code 时，判定邮箱素材已废，不再重试。
_ACCOUNT_DEAD_CODES = frozenset({
    "account_deactivated",   # 账号已删除/停用
    "account_deleted",
    "account_banned",
})

_ACCOUNT_DEAD_TEXT_MARKERS = (
    "account_deactivated",
    "account_deleted",
    "account_banned",
    "account deactivated",
    "account deleted",
    "account banned",
    "account has been deactivated",
    "account has been deleted",
    "account was deactivated",
    "account was deleted",
    "your account has been deactivated",
    "your account has been deleted",
    "your account was deactivated",
    "your account was deleted",
    "账号已停用",
    "账号已禁用",
    "账号已删除",
    "账户已停用",
    "账户已禁用",
    "账户已删除",
)


def detect_account_unusable_text(text: str) -> str:
    """从浏览器页面/异常文本里识别账号已废，返回规范 error_code；未命中返回空串。"""
    low = str(text or "").lower()
    for code in _ACCOUNT_DEAD_CODES:
        if code in low:
            return code
    if any(marker in low for marker in _ACCOUNT_DEAD_TEXT_MARKERS):
        if "delete" in low or "删除" in low:
            return "account_deleted"
        if "ban" in low or "封" in low:
            return "account_banned"
        return "account_deactivated"
    return ""


def detect_account_unusable_response_body(body: str) -> str:
    """
    按纯协议模式同源逻辑，从接口响应 JSON 的 error.code 识别账号已废。

    这不是页面文字识别；用于浏览器/指纹浏览器拦截
    /api/accounts/email-otp/validate 响应后，读取响应体里的结构化错误码。
    """
    try:
        payload = json.loads(body or "")
    except Exception:
        return ""
    err = payload.get("error") if isinstance(payload, dict) else None
    code = ""
    if isinstance(err, dict):
        code = str(err.get("code") or "")
    elif isinstance(payload, dict):
        code = str(payload.get("code") or payload.get("error_code") or "")
    return code if code in _ACCOUNT_DEAD_CODES else ""


def _extract_error_code(resp) -> str:
    """从响应体 JSON 里抽 error.code（拿不到返回空串）。"""
    try:
        payload = resp.json()
    except Exception:
        return ""
    err = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(err, dict):
        return str(err.get("code") or "")
    return ""


def parse_auth_step_response(resp, step: str, *, accepted_statuses=(200,)) -> dict:
    """认证 JSON 成功必须同时满足 HTTP 状态、对象结构和业务状态。"""
    code = _extract_error_code(resp)
    if code in _ACCOUNT_DEAD_CODES:
        raise AccountUnusableError(f"账号已废弃（{code}）", error_code=code)
    resp.raise_for_status()
    if resp.status_code not in accepted_statuses:
        error = RuntimeError(f"{step} 返回非预期状态: {resp.status_code}")
        error.response = resp
        raise error
    try:
        data = resp.json()
    except ValueError as exc:
        raise RuntimeError(f"{step} 返回非 JSON 响应") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"{step} 返回非对象 JSON")
    if data.get("success") is False or data.get("error"):
        code = _extract_error_code(resp)
        if code in _ACCOUNT_DEAD_CODES:
            raise AccountUnusableError(f"账号已废弃（{code}）", error_code=code)
        error = RuntimeError(f"{step} 返回业务失败: {code or '未提供错误码'}")
        error.response = resp
        raise error
    return data


def _proxy_retry_config() -> tuple[int, float]:
    """读取可热加载的代理网络重试配置，并约束异常配置值。"""
    try:
        attempts = max(1, int(getattr(_protocol_cfg, "OPENAI_PROXY_RETRY_MAX_ATTEMPTS", 3)))
    except (TypeError, ValueError, OverflowError):
        attempts = 3
    try:
        delay = float(getattr(_protocol_cfg, "OPENAI_PROXY_RETRY_DELAY", 1.0))
    except (TypeError, ValueError, OverflowError):
        delay = 1.0
    delay = max(0.0, delay) if math.isfinite(delay) else 1.0
    return attempts, delay


def _is_transient_network_error(exc: Exception) -> bool:
    """识别可重试的临时性网络错误（TLS / 连接超时 / 连接重置 / 代理拒绝）。"""
    from core.registration_service import StopRequested
    from core.codex_retry_service import CodexRetryStopped
    if isinstance(exc, (StopRequested, CodexRetryStopped, TypeError, ValueError)) or getattr(exc, '_socks_connect_retry_exhausted', False):
        return False
    name = type(exc).__name__
    msg = str(exc).lower()
    transient_classes = ("SSLError", "ConnectionError", "Timeout", "CurlError", "ProxyError")
    if any(t.lower() in name.lower() for t in transient_classes):
        return True
    transient_keywords = (
        "wrong_version_number",      # 代理给了非 TLS 响应
        "tls connect",
        "ssl",
        "connection reset",
        "broken pipe",
        "brokenpipe",
        "connection refused",
        "timed out",
        "proxy",
        "curl: (97)",                # SOCKS5 连接目标主机失败
        "curl: (35)",
        "curl: (52)",                # empty reply from server
        "curl: (56)",                # network recv failure
    )
    return any(k in msg for k in transient_keywords)


def _is_retryable_authorize_error(exc: Exception) -> bool:
    """authorize 导航的 403/429/5xx 可在同一会话内复用新 CF Cookie 重试。"""
    from core.registration_service import StopRequested
    from core.codex_retry_service import CodexRetryStopped
    if isinstance(exc, (StopRequested, CodexRetryStopped, TypeError, ValueError)) or getattr(exc, '_socks_connect_retry_exhausted', False):
        return False
    response = getattr(exc, "response", None)
    try:
        status = int(getattr(response, "status_code", 0) or 0)
    except (TypeError, ValueError):
        status = 0
    if status in (403, 408, 425, 429) or status >= 500:
        return True
    text = str(exc or "").lower()
    return _is_transient_network_error(exc) or any(
        marker in text for marker in (
            "http 403", "http error 403", "status=403",
            "http 429", "http error 429", "status=429", "熔断冷却",
        )
    )


def _exception_http_status(exc: Exception) -> int:
    """尽量从 curl/requests 风格异常中读取 HTTP 状态码。"""
    try:
        return int(getattr(getattr(exc, "response", None), "status_code", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _reset_retryable_circuit(session: BrowserSession) -> None:
    """仅清除本地熔断，保留当前 Session 的 Cookie Jar 和完整身份上下文。"""
    reset = getattr(session, "reset_circuit_breaker", None)
    if callable(reset):
        reset()
    else:
        session.blocked_until = 0.0
        session.blocked_reason = ""


def _check_stop_requested() -> None:
    """懒加载任务服务，避免模块导入阶段形成 main/registration_service 循环依赖。"""
    from core.registration_service import check_stop_requested
    check_stop_requested()


def _interruptible_sleep(seconds: float, interval: float = 0.25) -> None:
    """分段等待，使 WebUI 手动停止无需等完整指数退避结束。"""
    deadline = time.monotonic() + max(0.0, float(seconds))
    while True:
        _check_stop_requested()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(max(0.01, interval), remaining))


def _request_with_proxy_retry(session: BrowserSession, label: str, fn, *, retry_http: bool = True):
    """对代理/TLS/超时及可恢复 HTTP 错误进行有限指数退避重试。"""
    max_attempts, retry_delay = _proxy_retry_config()
    if not retry_http:
        max_attempts = min(max_attempts, 3)
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        _check_stop_requested()
        try:
            response = fn()
            if retry_http:
                response.raise_for_status()
            if attempt > 1:
                logger.info("[%s] 代理链路重试成功 (%s/%s)", label, attempt, max_attempts)
            return response
        except Exception as exc:
            last_exc = exc
            retryable = (_is_retryable_authorize_error(exc) if retry_http else
                         _exception_http_status(exc) == 0 and _is_transient_network_error(exc))
            if not retryable or attempt >= max_attempts:
                raise
            _reset_retryable_circuit(session)
            backoff = retry_delay * (2 ** (attempt - 1))
            logger.warning(
                "[%s] 代理链路临时失败 (%s/%s): %s: %s，保留当前会话，%.1fs 后重试",
                label, attempt, max_attempts, type(exc).__name__, str(exc)[:180], backoff,
            )
            _interruptible_sleep(backoff)
    raise last_exc if last_exc else RuntimeError(f"{label} 重试耗尽但无异常记录")


def network_preflight(session: BrowserSession) -> None:
    """
    注册前网络预检：只建立边缘节点/cookie/基础连通性，不携带邮箱、不触发 OTP。

    这样真正会“烧邮箱”的 authorize 重定向发生前，已经确认当前代理、TLS
    impersonate、ChatGPT/Auth/Sentinel 三段链路都可达。
    """
    # 成功 Roxy 链路在 OAuth authorize 前只访问 ChatGPT 登录页；提前直打
    # auth/log-in 和 Sentinel frame 会制造浏览器中不存在的跨站访问序列。
    timeout = max(1.0, float(getattr(_protocol_cfg, "OPENAI_PREFLIGHT_TIMEOUT", 12.0)))
    checks = [
        ("chatgpt-auth-login", lambda: session.get(
            "https://chatgpt.com/auth/login",
            # 成功浏览器样本是地址栏级顶层导航：无 Referer、
            # Sec-Fetch-Site=none。伪造同源 Referer/缓存刷新头会触发 CF challenge。
            headers=session.get_chatgpt_navigate_headers(referer=""),
            allow_redirects=True,
            timeout=timeout,
        )),
    ]
    for label, fn in checks:
        resp = _request_with_proxy_retry(session, f"预检:{label}", fn)
        sync = getattr(session, "sync_device_id_from_cookies", None)
        if callable(sync):
            sync("chatgpt.com")
        observe = getattr(session, "observe_chatgpt_document", None)
        if callable(observe):
            observe(resp)


def follow_authorize(session: BrowserSession, authorize_url: str) -> str:
    """
    步骤4: 跟随 authorize URL 重定向。
    GET auth.openai.com/api/accounts/authorize?...

    这个请求会产生一系列重定向，建立 auth.openai.com 的 session cookies。
    遇到临时性网络错误（代理抽风 / TLS 握手失败 等）会自动重试。

    Args:
        session: 浏览器会话
        authorize_url: 从步骤3获取的 authorize URL
    """
    from core.registration_service import StopRequested
    headers = session.get_auth_navigate_headers(referer="https://chatgpt.com/", user_initiated=False)

    max_attempts, retry_delay = _proxy_retry_config()
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            _check_stop_requested()
            logger.info(f"[步骤4] 跟随 authorize URL 重定向 (尝试 {attempt}/{max_attempts})...")
            resp = session.get(authorize_url, headers=headers, allow_redirects=True)
            resp.raise_for_status()
            final_url = str(getattr(resp, "url", "") or "")
            sync = getattr(session, "sync_device_id_from_cookies", None)
            if callable(sync):
                sync("auth.openai.com")
            _rotate_document_navigation_id(session)
            logger.info(f"[步骤4] 重定向完成, 最终URL: {final_url}")
            return final_url
        except StopRequested:
            raise
        except Exception as exc:
            last_exc = exc
            if _exception_http_status(exc) == 403:
                if attempt >= max_attempts:
                    logger.warning("[步骤4] authorize HTTP 403，已达到最大重试次数")
                    raise
                _reset_retryable_circuit(session)
                backoff = retry_delay * (2 ** (attempt - 1))
                logger.warning(
                    "[步骤4] authorize HTTP 403，保留当前指纹和 Cookie，%.1fs 后重试 (%s/%s)",
                    backoff, attempt, max_attempts,
                )
                _interruptible_sleep(backoff)
                continue
            if not _is_retryable_authorize_error(exc):
                # 非临时性错误（比如 4xx 业务错误）直接抛出，不重试
                raise
            if attempt >= max_attempts:
                break
            # 首次 403 常会同时刷新 __cf_bm；保留同一个 BrowserSession/Cookie
            # Jar，只清掉本地熔断后重试，不能重建会话丢掉该 Cookie。
            _reset_retryable_circuit(session)
            backoff = retry_delay * (2 ** (attempt - 1))
            logger.warning(
                f"[步骤4] authorize 临时失败 ({type(exc).__name__}: {str(exc)[:120]})，"
                f"保留当前 session/deviceId/CF Cookie，{backoff:.1f}s 后重试..."
            )
            _interruptible_sleep(backoff)

    # 三次都失败：抛出最后一次异常
    raise last_exc if last_exc else RuntimeError("步骤4 重试耗尽但无异常记录")


def _validate_sentinel_response(data, request_p: str) -> dict:
    """在网络边界校验 challenge，避免坏响应进入 SDK 或产生 AttributeError。"""
    if not isinstance(data, dict):
        raise RuntimeError("Sentinel challenge 必须为 JSON 对象")
    if data.get("success") is False or data.get("error") or data.get("e"):
        raise RuntimeError("Sentinel challenge 返回业务失败")
    token = data.get("token")
    if not isinstance(token, str) or not token.strip():
        raise RuntimeError("Sentinel challenge 缺少有效 token")
    result = dict(data)
    for key in ("proofofwork", "turnstile", "so"):
        value = result.get(key)
        if value is None:
            result.pop(key, None)
        elif not isinstance(value, dict):
            raise RuntimeError(f"Sentinel challenge 的 {key} 必须为对象")
    result["_request_p"] = request_p
    return result


def _sentinel_document_cookie(session) -> str:
    getter = getattr(session, "auth_document_cookie", None)
    if callable(getter):
        return getter()
    getter = getattr(session, "auth_cookie_header", None)
    return getter() if callable(getter) else f"oai-did={session.device_id}"


def request_sentinel_token(session: BrowserSession, flow: str) -> dict:
    """
    步骤6/9/11: 请求 Sentinel Token。
    POST https://sentinel.openai.com/backend-api/sentinel/req

    Args:
        session: 浏览器会话
        flow: 流程类型
            - "username_password_create": 步骤6
            - "email_otp_validate": 步骤9
            - "oauth_create_account": 步骤11

    Returns:
        sentinel 响应 JSON，包含 token、turnstile、proofofwork 等
    """
    sdk_path = resolve_sentinel_sdk(session)
    iframe_flow = flow == "username_password_create"
    context_name = "password" if iframe_flow else "top_level"
    ready_contexts = getattr(session, "_sentinel_frame_contexts", None)
    if not isinstance(ready_contexts, set):
        ready_contexts = set()
        setattr(session, "_sentinel_frame_contexts", ready_contexts)
    if context_name not in ready_contexts:
        # 成功浏览器在两个 SDK 实例首次 req 前都会装载同一个 Sentinel iframe。
        # 放在 authorize 后按需执行，避免预检阶段制造不存在的跨站访问序列。
        SENTINEL_SV = sentinel_sdk_version(session)
        frame_url = f"https://sentinel.openai.com/backend-api/sentinel/frame.html?sv={SENTINEL_SV}"
        frame_headers = session.get_sentinel_frame_headers(user_initiated=iframe_flow)
        frame_resp = _request_with_proxy_retry(
            session,
            f"Sentinel iframe:{flow}",
            lambda: session.get(frame_url, headers=frame_headers, allow_redirects=True),
        )
        ready_contexts.add(context_name)

    url = "https://sentinel.openai.com/backend-api/sentinel/req"

    # 生成 p 字段（浏览器指纹）
    sentinel_sid = getattr(
        session,
        "sentinel_iframe_sid" if iframe_flow else "sentinel_sid",
        session.device_id,
    )
    profile = dict(getattr(session, "browser_profile", None) or {})
    profile["build_id"] = None
    # frame.html 自身位于 /backend-api/，但真实 SDK 在生成 p[5] 时抽到的是
    # 带版本号的 /sentinel/<sv>/sdk.js。密码 iframe 与后续顶层 context 相同。
    profile["script_src_samples"] = [
        f"https://sentinel.openai.com/sentinel/{sentinel_sdk_version(session)}/sdk.js"
    ]
    context_p = getattr(session, "_sentinel_context_p", None)
    if not isinstance(context_p, dict):
        context_p = {}
        setattr(session, "_sentinel_context_p", context_p)
    p = generate_sentinel_requirements(flow=flow, device_id=session.device_id,
                                      sentinel_sid=sentinel_sid, browser_profile=profile, sdk_path=sdk_path,
                                      cookie=_sentinel_document_cookie(session))
    context_p[context_name] = p

    # 构建请求体
    body = build_sentinel_request_body(p, session.device_id, flow)

    headers = session.get_sentinel_headers()

    logger.info(f"[Sentinel] 请求 sentinel token, flow={flow}")
    resp = _request_with_proxy_retry(
        session,
        f"Sentinel token:{flow}",
        lambda: session.post(url, headers=headers, data=body),
    )

    data = _validate_sentinel_response(resp.json(), p)
    logger.info(f"[Sentinel] 获取 sentinel token 成功, persona={data.get('persona')}")

    if data.get("proofofwork", {}).get("required"):
        seed = data["proofofwork"].get("seed")
        difficulty = data["proofofwork"].get("difficulty")
        logger.info(f"[Sentinel] 需要 PoW: seed={seed}, difficulty={difficulty}")

    # 增强诊断：哪些反爬机制被要求
    requires = []
    if data.get("turnstile", {}).get("required"):
        requires.append("turnstile")
    if data.get("so", {}).get("required"):
        requires.append("so")
    if data.get("proofofwork", {}).get("required"):
        requires.append("pow")
    logger.info(f"[Sentinel] 服务端要求项: {requires or '无'}")

    return data


def request_password_sentinel_bundle(session: BrowserSession) -> dict:
    """复现密码页 iframe 首次加载时的 Sentinel flow bundle。

    当前 Web 页面会用同一个 iframe SDK 实例、同一份 ``p`` 和同一个 SID 依次
    探测 ``email_otp_validate``、``username_password_create``、
    ``authorize_continue``。真正提交 user/register 时只消费 password flow 的
    challenge；另外两个响应仅用于让服务端看到与页面一致的 capability 初始化。
    """
    sdk_path = resolve_sentinel_sdk(session)
    context_name = "password"
    ready_contexts = getattr(session, "_sentinel_frame_contexts", None)
    if not isinstance(ready_contexts, set):
        ready_contexts = set()
        setattr(session, "_sentinel_frame_contexts", ready_contexts)
    if context_name not in ready_contexts:
        SENTINEL_SV = sentinel_sdk_version(session)
        frame_url = f"https://sentinel.openai.com/backend-api/sentinel/frame.html?sv={SENTINEL_SV}"
        _request_with_proxy_retry(
            session,
            "Sentinel iframe:password bundle",
            lambda: session.get(
                frame_url,
                headers=session.get_sentinel_frame_headers(user_initiated=True),
                allow_redirects=True,
            ),
        )
        ready_contexts.add(context_name)

    profile = dict(getattr(session, "browser_profile", None) or {})
    profile["build_id"] = None
    SENTINEL_SV = sentinel_sdk_version(session)
    profile["script_src_samples"] = [
        f"https://sentinel.openai.com/sentinel/{SENTINEL_SV}/sdk.js"
    ]
    sid = getattr(session, "sentinel_iframe_sid", session.device_id)
    # 浏览器样本的三条 req 携带完全相同的 p，而不是每个 flow 重新随机一次。
    p = generate_sentinel_requirements(flow="email_otp_validate", device_id=session.device_id,
                                      sentinel_sid=sid, browser_profile=profile, sdk_path=sdk_path,
                                      cookie=_sentinel_document_cookie(session))
    context_p = getattr(session, "_sentinel_context_p", None)
    if not isinstance(context_p, dict):
        context_p = {}
        setattr(session, "_sentinel_context_p", context_p)
    context_p[context_name] = p
    responses: dict[str, dict] = {}
    for flow in (
        "email_otp_validate",
        "username_password_create",
        "authorize_continue",
    ):
        body = build_sentinel_request_body(p, session.device_id, flow)
        resp = _request_with_proxy_retry(
            session,
            f"Sentinel password bundle:{flow}",
            lambda body=body: session.post(
                "https://sentinel.openai.com/backend-api/sentinel/req",
                headers=session.get_sentinel_headers(),
                data=body,
            ),
        )
        responses[flow] = _validate_sentinel_response(resp.json(), p)
    logger.info("[Sentinel] 密码页 flow bundle 初始化完成")
    return responses["username_password_create"]


def _format_sentinel_so_header(value, *, challenge: str, device_id: str, flow: str) -> str:
    """SDK SO 通常已是完整 JSON 头；不可再把整个 JSON 作为 so 字段包一遍。"""
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError("SDK SO token 必须为非空字符串")
    if value.lstrip().startswith("{"):
        try:
            data = json.loads(value)
        except ValueError as exc:
            raise RuntimeError("SDK SO token JSON 无效") from exc
        if not isinstance(data, dict) or not isinstance(data.get("so"), str) or not data["so"].strip():
            raise RuntimeError("SDK SO token 缺少有效 so 字段")
        if "e" in data or "error" in data:
            raise RuntimeError("SDK SO token 返回错误")
        for key, expected in (("c", challenge), ("id", device_id), ("flow", flow)):
            if key in data and data[key] != expected:
                raise RuntimeError(f"SDK SO token 的 {key} 与当前请求不匹配")
            data[key] = expected
    else:
        # 兼容旧 SDK 返回裸 SO 值的接口，不把已封装对象二次编码。
        data = {"so": value, "c": challenge, "id": device_id, "flow": flow}
    return json.dumps(data, separators=(",", ":"))


def build_sentinel_header(session: BrowserSession, sentinel_resp: dict, flow: str) -> tuple:
    """
    根据 sentinel 响应构建 openai-sentinel-token 和 openai-sentinel-so-token 请求头值。

    实现策略：把 challenge 喂给 openai_sentinel_quickjs.js（Node + sdk.js 在 vm 沙箱中执行），
    让真实 SDK 自己产出包含 turnstile / so / pow 的最终 token，避免硬塞 dx 被风控拒绝。

    Args:
        session: 浏览器会话（提供 device_id 与 user_agent，必须与后续 HTTP 请求保持一致）
        sentinel_resp: sentinel/req 的响应 JSON
        flow: 流程类型，必须与请求 challenge 时传入的 flow 完全一致

    Returns:
        (sentinel_header, so_header) 元组
        sentinel_header: openai-sentinel-token 请求头的值（runner 直接产出的 JSON 字符串）
        so_header: openai-sentinel-so-token 请求头的值（若 SDK 输出含 so 字段则填充，否则为 None）
    """
    from config import USER_AGENT

    iframe_flow = flow == "username_password_create"
    sentinel_sid = getattr(
        session,
        "sentinel_iframe_sid" if iframe_flow else "sentinel_sid",
        None,
    )
    sdk_path = getattr(session, "_sentinel_sdk_path", None)
    header_value = generate_sentinel_token(
        challenge=sentinel_resp,
        flow=flow,
        device_id=session.device_id,
        user_agent=(getattr(session, "browser_profile", {}) or {}).get("user_agent") or USER_AGENT,
        browser_profile=getattr(session, "browser_profile", None),
        sentinel_sid=sentinel_sid,
        react_listening_key=getattr(session, "react_listening_key", None),
        react_container_key=getattr(session, "react_container_key", None),
        react_resources_key=getattr(session, "react_resources_key", None),
        cookie=_sentinel_document_cookie(session),
        sdk_path=sdk_path if isinstance(sdk_path, Path) else None,
    )

    # 解析 runner 输出，单独抽出 so 字段填充 openai-sentinel-so-token
    so_header = None
    try:
        parsed = json.loads(header_value)
        # runner 的 _so 仅用于进程间传递，不能混进主 sentinel-token 请求头。
        internal_so = parsed.pop("_so", None)
        legacy_so = parsed.pop("so", None)
        so_value = internal_so or legacy_so
        header_value = json.dumps(parsed, separators=(',', ':'))
        if so_value:
            so_header = _format_sentinel_so_header(
                so_value, challenge=parsed.get("c", sentinel_resp.get("token", "")),
                device_id=session.device_id, flow=flow,
            )
            logger.info(f"[Sentinel] 检测到 SO 字段，已构建 so-token 头")
    except (ValueError, TypeError) as exc:
        raise RuntimeError("Sentinel runner 输出解析失败，停止提交") from exc

    if isinstance(sentinel_resp.get("so"), dict) and sentinel_resp["so"].get("required") is True and not so_header:
        raise RuntimeError("Sentinel 服务端要求 SO，但 SDK 未返回 SO token")

    return header_value, so_header


def generate_registration_password(length: int = 14) -> str:
    """生成与 Roxy 注册一致的强密码；配置 REGISTER_PASSWORD 时优先使用。"""
    try:
        from config import register as register_cfg
        configured = str(getattr(register_cfg, "REGISTER_PASSWORD", "") or "").strip()
        if configured:
            return configured
    except Exception:
        pass
    length = max(8, min(int(length), 64))
    groups = (
        "ABCDEFGHJKLMNPQRSTUVWXYZ",
        "abcdefghjkmnpqrstuvwxyz",
        "23456789",
        "!@#$%^&*?_-+=",
    )
    chars = [secrets.choice(group) for group in groups]
    alphabet = "".join(groups)
    chars.extend(secrets.choice(alphabet) for _ in range(length - len(chars)))
    random.SystemRandom().shuffle(chars)
    return "".join(chars)


def navigate_create_account_password(
    session: BrowserSession,
    current_url: str | None = None,
) -> str:
    """进入注册密码页，确保协议注册不再走无密码 OTP 分支。"""
    current = _auth_page_url(current_url) if current_url else ""
    if urlparse(current).path.rstrip("/") == "/create-account/password":
        return current

    url = "https://auth.openai.com/create-account/password"
    referer = current if current.startswith("https://auth.openai.com/") else "https://auth.openai.com/"
    headers = session.get_auth_navigate_headers(referer=referer)
    headers["sec-fetch-site"] = "same-origin"
    headers["sec-fetch-user"] = "?1"
    logger.info("[步骤5] 切换到创建账号密码页...")
    resp = session.get(url, headers=headers, allow_redirects=True)
    resp.raise_for_status()
    _rotate_document_navigation_id(session)
    final_url = str(getattr(resp, "url", "") or url)
    if urlparse(_auth_page_url(final_url)).path.rstrip("/") != "/create-account/password":
        raise RuntimeError(f"无法进入注册密码页，最终落点: {final_url}")
    logger.info("[步骤5] 已进入创建账号密码页")
    return final_url


def register_user(
    session: BrowserSession,
    email: str,
    password: str,
    sentinel_header: str,
    so_header: str | None = None,
) -> dict:
    """按成功 Roxy 样本提交邮箱和密码，返回 OTP 发送导航地址。"""
    url = "https://auth.openai.com/api/accounts/user/register"
    headers = session.get_auth_headers(referer="https://auth.openai.com/create-account/password")
    headers.pop("origin", None)
    headers["openai-sentinel-token"] = sentinel_header
    if so_header:
        headers["openai-sentinel-so-token"] = so_header
    body = json.dumps({"password": password, "username": email}, separators=(",", ":"))
    logger.info("[步骤7] 提交邮箱和密码：%s", email)
    resp = session.post(url, headers=headers, data=body)
    if resp.status_code != 200:
        logger.error("[步骤7] user/register 失败 status=%s body=%s", resp.status_code, (resp.text or "")[:500])
    if resp.status_code == 400 and _extract_error_code(resp) == "invalid_auth_step":
        error = RegistrationInvalidAuthStepError("user/register 失败: HTTP 400 invalid_auth_step")
        error.response = resp
        raise error
    return parse_auth_step_response(resp, "user/register")


def navigate_email_otp_send(session: BrowserSession, continue_url: str | None = None) -> str:
    """跟随 user/register 返回地址发送 OTP，并建立新的验证页 document 状态。"""
    url = _auth_page_url(continue_url or "https://auth.openai.com/api/accounts/email-otp/send")
    headers = session.get_auth_navigate_headers(referer="https://auth.openai.com/create-account/password")
    headers["sec-fetch-site"] = "same-origin"
    headers["sec-fetch-user"] = "?1"
    resp = session.get(url, headers=headers, allow_redirects=True)
    resp.raise_for_status()
    _rotate_document_navigation_id(session)
    final_url = str(getattr(resp, "url", "") or "")
    if urlparse(_auth_page_url(final_url)).path.rstrip("/") != "/email-verification":
        raise RuntimeError(f"OTP 发送导航落点异常: {final_url}")
    return final_url

# def get_create_account_page(session: BrowserSession) -> None:
#     """
#     [备用] 步骤5: 访问创建账号-密码页面（密码分支）。
#     GET https://auth.openai.com/create-account/password
#     """
#     url = "https://auth.openai.com/create-account/password"
#     headers = session.get_auth_navigate_headers(referer="https://auth.openai.com/email-verification")
#     headers["sec-fetch-site"] = "same-origin"
#
#     logger.info("[步骤5] 访问创建账号-密码页（切换密码分支）...")
#     resp = session.get(url, headers=headers, allow_redirects=True)
#     resp.raise_for_status()
#     logger.info(f"[步骤5] 创建账号-密码页访问成功, 落点: {resp.url}")


# def register_user(session: BrowserSession, email: str, password: str, sentinel_header: str) -> dict:
#     """
#     [备用] 步骤7: 提交注册请求（邮箱+密码）。
#     POST https://auth.openai.com/api/accounts/user/register
#
#     Returns:
#         注册响应 JSON，例如:
#         {
#             "continue_url": "https://auth.openai.com/api/accounts/email-otp/send",
#             "method": "GET",
#             "page": {"type": "email_otp_send", "backstack_behavior": "default"}
#         }
#     """
#     url = "https://auth.openai.com/api/accounts/user/register"
#
#     headers = session.get_auth_headers(referer="https://auth.openai.com/create-account/password")
#     headers["openai-sentinel-token"] = sentinel_header
#
#     body = json.dumps({
#         "password": password,
#         "username": email,
#     })
#
#     logger.info(f"[步骤7] 提交注册请求, 邮箱: {email}")
#     resp = session.post(url, headers=headers, data=body)
#
#     if resp.status_code != 200:
#         logger.error(f"[步骤7] 请求失败, 状态码: {resp.status_code}")
#         logger.error(f"[步骤7] 响应内容: {resp.text}")
#         resp.raise_for_status()
#
#     data = resp.json()
#     logger.info(f"[步骤7] 注册请求成功: {data.get('page', {}).get('type')}")
#     return data


# def send_email_otp(session: BrowserSession) -> None:
#     """
#     [备用] 步骤8: 触发发送邮箱验证码。
#     GET https://auth.openai.com/api/accounts/email-otp/send
#     """
#     url = "https://auth.openai.com/api/accounts/email-otp/send"
#
#     headers = session.get_auth_navigate_headers(referer="https://auth.openai.com/create-account/password")
#     headers["sec-fetch-site"] = "same-origin"
#     headers["sec-fetch-user"] = "?1"
#
#     logger.info("[步骤8] 触发发送邮箱验证码...")
#     resp = session.get(url, headers=headers, allow_redirects=True)
#     logger.info(f"[步骤8] 验证码发送请求完成, 状态码: {resp.status_code}")


def navigate_about_you(session: BrowserSession, about_url: str | None = None) -> str:
    """进入 about-you 页面状态；服务端未返回 continue_url 时使用默认页面 URL 兜底。"""
    url = _auth_page_url(about_url or "https://auth.openai.com/about-you")
    headers = session.get_auth_navigate_headers(referer="https://auth.openai.com/email-verification", user_initiated=False)
    headers["sec-fetch-site"] = "same-origin"
    logger.info("[步骤10.5] 导航到 about-you 页面，建立资料页状态")
    resp = session.get(url, headers=headers, allow_redirects=True)
    if resp.status_code >= 400:
        raise RuntimeError(f"about-you 导航失败 status={resp.status_code}: {(resp.text or '')[:240]}")
    final_url = str(getattr(resp, "url", "") or url)
    if urlparse(_auth_page_url(final_url)).path.rstrip("/") != "/about-you":
        raise RuntimeError(f"about-you 导航未进入资料页: {final_url}")
    logger.info(f"[步骤10.5] about-you 导航完成，落点: {final_url}")
    return final_url


def send_email_otp(session: BrowserSession, referer: str = "https://auth.openai.com/email-verification") -> None:
    """重新发送邮箱验证码。用于验证码错误/过期后重新取码。"""
    url = "https://auth.openai.com/api/accounts/email-otp/send"
    headers = session.get_auth_navigate_headers(referer=referer)
    headers["sec-fetch-site"] = "same-origin"
    headers["sec-fetch-user"] = "?1"
    logger.info("[OTP] 请求重新发送邮箱验证码...")
    resp = session.get(url, headers=headers, allow_redirects=True)
    if resp.status_code >= 400:
        logger.warning("[OTP] 重新发送验证码失败 status=%s: %s", resp.status_code, (resp.text or '')[:300])
        resp.raise_for_status()
    _rotate_document_navigation_id(session)
    logger.info("[OTP] 重新发送验证码请求完成，status=%s", resp.status_code)


def validate_email_otp(session: BrowserSession, code: str, sentinel_header: str | None = None, so_header: str | None = None) -> dict:
    """
    步骤10: 提交邮箱验证码验证。
    POST https://auth.openai.com/api/accounts/email-otp/validate

    Args:
        session: 浏览器会话
        code: 6位数字验证码
        sentinel_header: openai-sentinel-token 头的值（email_otp_validate flow）

    Returns:
        验证响应 JSON，例如:
        {
            "continue_url": "https://auth.openai.com/about-you",
            "method": "GET",
            "page": {"type": "about_you", "backstack_behavior": "default"}
        }
    """
    url = "https://auth.openai.com/api/accounts/email-otp/validate"

    headers = session.get_auth_headers(referer="https://auth.openai.com/email-verification")
    headers.pop("origin", None)
    if sentinel_header:
        headers["openai-sentinel-token"] = sentinel_header
    if so_header:
        headers["openai-sentinel-so-token"] = so_header
        logger.info("[步骤10] 已添加 openai-sentinel-so-token 头")

    body = json.dumps({"code": code})

    logger.info("[步骤10] 提交邮箱验证码（验证码已隐藏）")
    # 只重试传输异常；HTTP/业务拒绝仍交给下方原有分类，不重跑注册。
    resp = _request_with_proxy_retry(
        session, "步骤10:邮箱验证码", lambda: session.post(url, headers=headers, data=body),
        retry_http=False,
    )

    err_code = _extract_error_code(resp)
    if err_code in {"wrong_email_otp_code", "invalid_email_otp_code", "expired_email_otp_code",
                    "email_otp_expired", "otp_expired", "invalid_otp"}:
        raise EmailOtpInvalidError(f"邮箱验证码无效或已过期: status={resp.status_code}, code={err_code}")
    if resp.status_code != 200:
        logger.error(f"[步骤10] 请求失败, 状态码: {resp.status_code}")
        logger.error(f"[步骤10] 响应内容: {resp.text}")
        # 先看是不是"账号已废"——这类邮箱再试也没用，单独抛出让上层标 failed
        err_code = _extract_error_code(resp)
        if err_code in _ACCOUNT_DEAD_CODES:
            raise AccountUnusableError(
                f"账号已废弃（{err_code}），邮箱不可再用", error_code=err_code,
            )
        low = (resp.text or '').lower()
        if not err_code and resp.status_code in (400, 401, 422) and any(k in low for k in (
            'invalid code', 'incorrect code', 'expired code', 'invalid otp', 'expired otp',
            '验证码', '認証コード', '確認コード', 'コード'
        )):
            raise EmailOtpInvalidError(f"邮箱验证码无效或已过期: status={resp.status_code}, body={(resp.text or '')[:240]}")
        resp.raise_for_status()

    data = parse_auth_step_response(resp, "email-otp/validate")
    page = data.get('page')
    page_type = page.get('type') if isinstance(page, dict) else None
    logger.info(f"[步骤10] 验证码验证成功: {page_type}")
    logger.info(f"[步骤10] 验证响应摘要: {json.dumps(data, ensure_ascii=False)[:1000]}")
    return data


def create_account(session: BrowserSession, name: str, birthday: str, sentinel_header: str, so_header: str = None) -> dict:
    """
    步骤12: 提交用户信息，完成注册。
    POST https://auth.openai.com/api/accounts/create_account

    Args:
        session: 浏览器会话
        name: 用户显示名称
        birthday: 生日，格式 "YYYY-MM-DD"
        sentinel_header: openai-sentinel-token 头的值
        so_header: openai-sentinel-so-token 头的值

    Returns:
        创建账号响应 JSON
    """
    url = "https://auth.openai.com/api/accounts/create_account"

    headers = session.get_auth_headers(referer="https://auth.openai.com/about-you")
    headers.pop("origin", None)
    headers["openai-sentinel-token"] = sentinel_header
    if so_header:
        headers["openai-sentinel-so-token"] = so_header
        logger.info(f"[步骤12] 已添加 openai-sentinel-so-token 头")

    body = json.dumps({
        "name": name,
        "birthdate": birthday,
    })

    logger.info(f"[步骤12] 提交用户信息, 名称: {name}, 生日: {birthday}")
    resp = session.post(url, headers=headers, data=body)

    if resp.status_code != 200:
        logger.error(f"[步骤12] 请求失败, 状态码: {resp.status_code}")
        logger.error(f"[步骤12] 响应内容: {resp.text}")

    data = parse_auth_step_response(resp, "create_account")
    log_cookies = getattr(session, "log_cookie_names", None)
    if callable(log_cookies):
        log_cookies("create_account_complete")
    logger.info("[步骤12] 创建接口返回成功，等待 OAuth 回调建立登录态")
    return data
