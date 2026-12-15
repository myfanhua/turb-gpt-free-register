# -*- coding: utf-8 -*-
"""
接码平台客户端。

用于 Codex OAuth "全新 session" 流程过 OpenAI 的 /phone-verification 手机号验证：
    1. acquire_number()       getNumber 取一个手机号（返回 激活ID + 号码）
    2. wait_for_sms_code()    轮询 getStatus 直到拿到短信验证码
    3. complete() / cancel()  setStatus 标记完成(6) / 取消(8)

当前支持：
    - GrizzlySMS：GET 文本接口，文档 https://api.grizzlysms.com
    - SMSBower：GET handler_api 兼容接口，文档 https://smsbower.app/cn/api?page=client
    - Tiger SMS：GET handler_api 接口，文档 https://tiger-sms.com/cn/api
    - L：本地 JSON 管理接口，文档 L_API.md
    - H：本地 JSON 管理接口，文档 H_API.md
    - local：本地号码池，按导入的接码 URL 获取短信

价格相关：每取一个号、收到短信都会计费，所以：
    - 取号后若收不到短信，必须 cancel(8) 释放，避免白扣钱；
    - 成功拿到码后 complete(6) 正式完成激活。
"""
import json
import logging
import re
import math
import random
import threading
import time
from decimal import Decimal, InvalidOperation
from typing import Callable
from urllib.parse import urljoin

from curl_cffi.requests import Session as CurlSession
from curl_cffi.requests.exceptions import ConnectionError as CurlConnectionError, Timeout as CurlTimeout

# 注意：用 `from config import codex` 而不是 `from config.codex import X`，
# 这样 WebUI 调 config.reload_all() 后，本模块通过 codex.X 读到的是最新值。
from config import codex as _cfg
from config import IMPERSONATE

logger = logging.getLogger(__name__)

# GrizzlySMS 规则：号码取出后 2 分钟内不允许取消（防薅号）。
# 这里留 5 秒缓冲，时间到了再发 setStatus=8。
_MIN_CANCEL_DELAY = 125

# 记录每个 activation_id 的取号时间，供 cancel() 判断是否要等。
# 用模块级 dict 而不是改 acquire_number 返回值，保持向后兼容。
_ACQUIRED_AT: dict[str, float] = {}


class SmsProviderError(RuntimeError):
    """接码平台通用错误。"""


class SmsNoNumbersError(SmsProviderError):
    """暂无可用号码（NO_NUMBERS），可换国家或稍后重试。"""


class SmsNoBalanceError(SmsProviderError):
    """余额不足（NO_BALANCE），必须充值，重试无意义——上层应立即停止。"""


class SmsCodeTimeout(SmsProviderError):
    """单个号等短信超时（OpenAI 没发或没到达）。"""


class _LocalSmsTransientError(SmsProviderError):
    """本地短信接口暂时不可用，不立即淘汰号码。"""


def _http() -> CurlSession:
    s = CurlSession(impersonate=IMPERSONATE)
    s.timeout = _cfg.SMS_REQUEST_TIMEOUT
    return s


def _provider() -> str:
    return str(getattr(_cfg, "SMS_PROVIDER", "grizzly") or "grizzly").strip().lower()


def _request_grizzly(http: CurlSession, params: dict) -> str:
    """
    发一个 GrizzlySMS API 请求，返回去空白的响应文本。
    统一识别公共错误码并抛对应异常。
    """
    base_params = {"api_key": _cfg.SMS_API_KEY}
    base_params.update(params)
    resp = http.get(_cfg.SMS_API_BASE, params=base_params)
    if resp.status_code != 200:
        raise SmsProviderError(
            f"GrizzlySMS HTTP {resp.status_code}: {(resp.text or '')[:200]}"
        )
    text = (resp.text or "").strip()

    # 公共错误码（任何 action 都可能返回）
    if text == "BAD_KEY":
        raise SmsProviderError("接码平台 API key 无效（BAD_KEY）")
    if text == "NO_BALANCE":
        raise SmsNoBalanceError("接码平台余额不足（NO_BALANCE），请充值")
    if text == "NO_NUMBERS":
        raise SmsNoNumbersError("接码平台暂无可用号码（NO_NUMBERS）")
    if text == "SERVICE_UNAVAILABLE_REGION":
        raise SmsProviderError("接码平台地区受限（SERVICE_UNAVAILABLE_REGION），请换 IP")
    if text in ("BAD_ACTION", "BAD_SERVICE", "BAD_STATUS"):
        raise SmsProviderError(f"接码平台请求参数错误：{text}")
    if text == "NO_ACTIVATION":
        raise SmsProviderError("激活 ID 不存在（NO_ACTIVATION）")
    if text.startswith("The service is prohibited"):
        raise SmsProviderError(f"该服务被平台禁售：{text}")

    return text


def _request_smsbower(http: CurlSession, params: dict) -> str:
    """发 SMSBower handler_api 请求，返回去空白的响应文本。"""
    api_key = str(getattr(_cfg, "SMSBOWER_API_KEY", "") or "").strip()
    if not api_key:
        raise SmsProviderError("SMSBower API Key 不能为空")
    base = str(getattr(_cfg, "SMSBOWER_API_BASE", "") or "").strip()
    if not base:
        raise SmsProviderError("SMSBOWER_API_BASE 不能为空")
    resp = http.get(base, params={"api_key": api_key, **params})
    text = (resp.text or "").strip()
    if resp.status_code != 200:
        raise SmsProviderError(f"SMSBower HTTP {resp.status_code}: {text[:200]}")
    if text in ("BAD_KEY", "BAD_ACTION", "BAD_SERVICE", "WRONG_SERVICE", "BAD_STATUS", "NO_ACTIVATION"):
        if text == "BAD_KEY":
            raise SmsProviderError("SMSBower API key 无效（BAD_KEY）")
        if text in ("BAD_SERVICE", "WRONG_SERVICE"):
            raise SmsProviderError(f"SMSBower 服务代码无效（{text}），OpenAI/ChatGPT 请填写 dr")
        if text == "NO_ACTIVATION":
            raise SmsProviderError("SMSBower 激活 ID 不存在（NO_ACTIVATION）")
        raise SmsProviderError(f"SMSBower 请求参数错误：{text}")
    if text in ("NO_NUMBERS", "NO_BALANCE", "NO_MONEY"):
        if text in ("NO_BALANCE", "NO_MONEY"):
            raise SmsNoBalanceError(f"SMSBower 余额不足（{text}），请充值")
        raise SmsNoNumbersError("SMSBower 暂无可用号码（NO_NUMBERS）")
    if text.startswith("The service is prohibited"):
        raise SmsProviderError(f"SMSBower 该服务被禁售：{text}")
    return text


class _TigerApiError(SmsProviderError):
    """保留新版错误代码与 info，供取消流程读取平台最短激活时长。"""
    def __init__(self, code: str, info: dict | None = None):
        self.code = code
        self.info = info if isinstance(info, dict) else {}
        super().__init__(f"Tiger SMS 请求失败：{code}")


def _request_tiger(http: CurlSession, params: dict, *, base: str | None = None,
                   api_key: str | None = None) -> dict | list:
    """统一解析新版 JSON 成功/错误信封；取号不重试、不回退 V1，避免重复购买。"""
    base = str(base if base is not None else _cfg.TIGER_SMS_API_BASE).strip()
    api_key = str(api_key if api_key is not None else _cfg.TIGER_SMS_API_KEY).strip()
    if not api_key:
        raise SmsProviderError("Tiger SMS API Key 不能为空")
    if not base:
        raise SmsProviderError("TIGER_SMS_API_BASE 不能为空")
    resp = http.get(base, params={**params, "api_key": api_key})
    text = (resp.text or "").strip()
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        data = None
    code = str(data.get("title") or data.get("error") or "") if isinstance(data, dict) else ""
    # 网关/鉴权仍可能返回纯文本错误，但不接受旧版文本成功响应。
    if not code and text in ("NO_BALANCE", "NO_NUMBERS", "NO_PROVIDERS", "BAD_KEY", "BAD_ACTION"):
        code = text
    if code == "NO_BALANCE":
        raise SmsNoBalanceError("Tiger SMS 余额不足（NO_BALANCE）")
    if code in ("NO_NUMBERS", "NO_PROVIDERS"):
        raise SmsNoNumbersError(f"Tiger SMS 暂无可用号码（{code}）")
    if code:
        raise _TigerApiError(code, data.get("info") if isinstance(data, dict) else None)
    if resp.status_code != 200:
        raise SmsProviderError(f"Tiger SMS HTTP {resp.status_code}")
    if not isinstance(data, (dict, list)):
        raise SmsProviderError(f"Tiger SMS {params.get('action')} 响应不是有效 JSON 对象/数组")
    return data


def get_tiger_catalog(service: str | None = None, http: CurlSession | None = None) -> dict:
    """只读目录：无 service 时取项目，有 service 时合并国家名称与该项目的价格/库存。"""
    own_http = http is None
    http = http or _http()
    try:
        def query(action: str, **params):
            return _request_tiger(http, {"action": action, **params})

        if service is None:
            data = query("getServicesList", lang="cn")
            if not isinstance(data, dict) or not isinstance(data.get("services"), list):
                raise SmsProviderError("Tiger SMS 项目目录格式异常")
            services = [
                {"code": str(item["code"]), "name": str(item.get("name") or item["code"])}
                for item in data["services"] if isinstance(item, dict) and item.get("code")
            ]
            return {"services": services}

        service = str(service).strip()
        if service.lower() in ("openai", "chatgpt"):
            service = "dr"
        if not service or len(service) > 100:
            raise SmsProviderError("Tiger SMS 项目代码不能为空或超过 100 字符")
        raw_countries = query("getCountries")
        if isinstance(raw_countries, dict):
            raw_countries = list(raw_countries.values())
        if not isinstance(raw_countries, list):
            raise SmsProviderError("Tiger SMS 国家目录格式异常")
        names = {
            str(item["id"]): str(item.get("chn") or item.get("eng") or item["id"])
            for item in raw_countries if isinstance(item, dict) and item.get("id") is not None
        }
        # getPricesV3 必须指定 country；getOffers 是官方新版跨国家批量报价接口。
        offers = query("getOffers", services=service)
        if not isinstance(offers, dict) or not isinstance(offers.get("data"), dict):
            raise SmsProviderError("Tiger SMS 报价目录格式异常")
        prices = offers["data"].get(service, {})
        if not isinstance(prices, dict):
            raise SmsProviderError("Tiger SMS 项目报价格式异常")
        countries = []
        for country_id, offer in prices.items():
            if not isinstance(offer, dict):
                continue
            try:
                price = float(offer["prices"]["default"])
                count = int(offer["counts"]["total"])
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(price) or price < 0 or count <= 0:
                continue
            buckets = []
            price_map = offer.get("map")
            if isinstance(price_map, dict):
                for raw_price, raw_count in price_map.items():
                    try:
                        bucket_price, bucket_count = Decimal(str(raw_price)), int(raw_count)
                    except (InvalidOperation, TypeError, ValueError, OverflowError):
                        continue
                    if not bucket_price.is_finite() or bucket_price <= 0 or bucket_count <= 0:
                        continue
                    buckets.append({"price": str(raw_price), "count": bucket_count})
            buckets.sort(key=lambda bucket: Decimal(bucket["price"]))
            countries.append({"id": str(country_id), "name": names.get(str(country_id), str(country_id)),
                              "price": price, "count": count, "buckets": buckets})
        countries.sort(key=lambda item: (Decimal(item["buckets"][0]["price"]) if item["buckets"] else Decimal(str(item["price"])), item["id"]))
        return {"service": service, "countries": countries, "currency": "USD"}
    finally:
        if own_http:
            http.close()


def _smsbower_number_params(service: str | None, country: str | None) -> dict:
    service_code = str(service or _cfg.SMS_SERVICE or "").strip()
    if service_code.lower() in ("openai", "chatgpt"):
        service_code = "dr"
    params = {
        "action": "getNumberV2" if bool(getattr(_cfg, "SMSBOWER_USE_V2", True)) else "getNumber",
        "service": service_code,
        "country": str((_cfg.SMS_COUNTRY if country is None else country) or "").strip(),
    }
    for key, value in (
        ("maxPrice", getattr(_cfg, "SMS_MAX_PRICE", "")),
        ("minPrice", getattr(_cfg, "SMSBOWER_MIN_PRICE", "")),
        ("providerIds", getattr(_cfg, "SMSBOWER_PROVIDER_IDS", "")),
        ("exceptProviderIds", getattr(_cfg, "SMSBOWER_EXCEPT_PROVIDER_IDS", "")),
        ("phoneException", getattr(_cfg, "SMSBOWER_PHONE_EXCEPTION", "")),
    ):
        value = str(value or "").strip()
        if value:
            params[key] = value
    return params


def _request_smsbower_number(http: CurlSession, params: dict) -> tuple[dict, str]:
    """按兼容性顺序取号，筛选无库存时放宽供应商条件。"""
    candidates: list[dict] = [dict(params)]
    if params.get("action") == "getNumberV2":
        candidates.append({**params, "action": "getNumber"})
    if params.get("providerIds"):
        without_provider = {key: value for key, value in params.items() if key != "providerIds"}
        candidates.append(without_provider)
        if params.get("action") == "getNumberV2":
            candidates.append({**without_provider, "action": "getNumber"})
    unique = []
    for candidate in candidates:
        if candidate not in unique:
            unique.append(candidate)
    for index, candidate in enumerate(unique):
        try:
            return candidate, _request_smsbower(http, candidate)
        except SmsNoNumbersError:
            if index + 1 < len(unique):
                logger.warning("[SMSBower] 取号筛选无库存，放宽条件重试：action=%s providerIds=%s", candidate.get("action"), candidate.get("providerIds", "-"))
                continue
            raise
        except SmsProviderError as exc:
            if candidate.get("action") == "getNumberV2" and "BAD_ACTION" in str(exc) and index + 1 < len(unique):
                logger.warning("[SMSBower] getNumberV2 不被当前接口支持，回退兼容接口")
                continue
            raise
    raise SmsProviderError("SMSBower 没有可用的取号请求方案")


def _l_url(path: str) -> str:
    base = str(getattr(_cfg, "L_API_BASE", "") or "").strip()
    if not base:
        raise SmsProviderError("L_API_BASE 不能为空")
    return urljoin(base.rstrip("/") + "/", path.lstrip("/"))


def _l_headers() -> dict:
    token = str(getattr(_cfg, "L_ADMIN_AUTH_CODE", "") or "").strip()
    if not token:
        raise SmsProviderError("L_ADMIN_AUTH_CODE 不能为空")
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }


def _post_l_json(http: CurlSession, path: str, payload: dict) -> dict:
    resp = http.post(_l_url(path), headers=_l_headers(), data=json.dumps(payload))
    text = (resp.text or "").strip()
    try:
        data = resp.json()
    except Exception:
        data = {}

    if resp.status_code != 200:
        msg = data.get("error") if isinstance(data, dict) else ""
        raise SmsProviderError(f"L HTTP {resp.status_code}: {(msg or text)[:200]}")
    if isinstance(data, dict) and data.get("error"):
        error = str(data.get("error") or "")
        raw = str(data.get("raw") or "")
        combined = f"{error} {raw}".strip()
        if "NO_BALANCE" in combined or "余额不足" in combined:
            raise SmsNoBalanceError(f"L 余额不足：{combined}")
        if "NO_NUMBERS" in combined or "暂无号码" in combined:
            raise SmsNoNumbersError(f"L 暂无可用号码：{combined}")
        raise SmsProviderError(f"L 请求失败：{combined}")
    if not isinstance(data, dict):
        raise SmsProviderError(f"L 响应不是 JSON 对象：{text[:200]}")
    return data


def _h_max_price(value) -> str:
    """匹配 H 服务的 ASCII 数字和 32 字符限制，不使用浮点数舍入限价。"""
    text = str(value if value is not None else "").strip()
    if not text:
        return ""
    error = "H 最高接受价格格式无效（元）：须为非负数字，输入和展开后最多 32 个字符"
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE]([+-]?[0-9]+))?", text) if len(text) <= 32 else None
    if match is None:
        raise SmsProviderError(error)
    mantissa, exponent = match.group(1), match.group(2) or "0"
    digits = mantissa.replace(".", "")
    if not any(char != "0" for char in digits):
        return ""
    point = len(mantissa.partition(".")[0]) + int(exponent)
    if abs(point) > 64:
        raise SmsProviderError(error)
    decimal = ("0." + "0" * -point + digits if point <= 0 else
               digits + "0" * (point - len(digits)) if point >= len(digits) else
               digits[:point] + "." + digits[point:])
    if "." in decimal:
        decimal = decimal.rstrip("0").rstrip(".")
    decimal = decimal.lstrip("0")
    if decimal.startswith("."):
        decimal = "0" + decimal
    if len(decimal) > 32:
        raise SmsProviderError(error)
    return text


def _h_url(path: str) -> str:
    base = str(getattr(_cfg, "H_API_BASE", "") or "").strip()
    if not base:
        raise SmsProviderError("H_API_BASE 不能为空")
    return urljoin(base.rstrip("/") + "/", path.lstrip("/"))


def _h_headers() -> dict:
    token = str(getattr(_cfg, "H_ADMIN_AUTH_CODE", "") or "").strip()
    if not token:
        raise SmsProviderError("H_ADMIN_AUTH_CODE 不能为空")
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }


def _post_h_json(http: CurlSession, path: str, payload: dict) -> dict:
    resp = http.post(_h_url(path), headers=_h_headers(), data=json.dumps(payload))
    text = (resp.text or "").strip()
    try:
        data = resp.json()
    except Exception:
        data = {}

    if resp.status_code != 200:
        msg = data.get("error") if isinstance(data, dict) else ""
        raise SmsProviderError(f"H HTTP {resp.status_code}: {(msg or text)[:200]}")
    if isinstance(data, dict) and data.get("error"):
        error = str(data.get("error") or "")
        raw = str(data.get("raw") or "")
        combined = f"{error} {raw}".strip()
        if "NO_BALANCE" in combined or "余额不足" in combined:
            raise SmsNoBalanceError(f"H 余额不足：{combined}")
        if "NO_NUMBERS" in combined or "暂无号码" in combined:
            raise SmsNoNumbersError(f"H 暂无可用号码：{combined}")
        raise SmsProviderError(f"H 请求失败：{combined}")
    if not isinstance(data, dict):
        raise SmsProviderError(f"H 响应不是 JSON 对象：{text[:200]}")
    return data


def _release_h_number(activation_id: str, http: CurlSession | None = None) -> dict:
    """调用 H_API /api/admin/h/release 释放单个号码。"""
    activation_id = str(activation_id or "").strip()
    if not activation_id:
        raise SmsProviderError("H release 缺少 id")
    own_http = http is None
    http = http or _http()
    try:
        data = _post_h_json(http, "/api/admin/h/release", {"id": activation_id})
        failed = data.get("failed") if isinstance(data, dict) else None
        if isinstance(failed, list) and failed:
            detail = json.dumps(failed, ensure_ascii=False)[:300]
            raise SmsProviderError(f"H release 失败 id={activation_id}: {detail}")
        released = data.get("released", data.get("updated", 0)) if isinstance(data, dict) else 0
        logger.info(f"[SMS:H] 已释放号码 id={activation_id}, released={released}")
        _ACQUIRED_AT.pop(activation_id, None)
        return data
    finally:
        if own_http:
            http.close()


def release_h_numbers(ids: list[str], http: CurlSession | None = None) -> dict:
    """批量释放 H 号码。"""
    ids = [str(x or "").strip() for x in (ids or []) if str(x or "").strip()]
    if not ids:
        raise SmsProviderError("H release 缺少 ids")
    own_http = http is None
    http = http or _http()
    try:
        data = _post_h_json(http, "/api/admin/h/release", {"ids": ids})
        released = data.get("released", data.get("updated", 0)) if isinstance(data, dict) else 0
        failed = data.get("failed") if isinstance(data, dict) else []
        logger.info(f"[SMS:H] 批量释放号码完成 released={released}, failed={len(failed) if isinstance(failed, list) else 0}")
        for activation_id in ids:
            _ACQUIRED_AT.pop(activation_id, None)
        return data
    finally:
        if own_http:
            http.close()


def _release_l_number(activation_id: str, http: CurlSession | None = None) -> dict:
    """调用 L_API /api/admin/l/release 释放单个号码。"""
    activation_id = str(activation_id or "").strip()
    if not activation_id:
        raise SmsProviderError("L release 缺少 id")
    own_http = http is None
    http = http or _http()
    try:
        data = _post_l_json(http, "/api/admin/l/release", {"id": activation_id})
        failed = data.get("failed") if isinstance(data, dict) else None
        if isinstance(failed, list) and failed:
            # 接口允许部分失败。单个释放时 failed 非空基本代表这个 id 释放失败。
            detail = json.dumps(failed, ensure_ascii=False)[:300]
            raise SmsProviderError(f"L release 失败 id={activation_id}: {detail}")
        released = data.get("released", data.get("updated", 0)) if isinstance(data, dict) else 0
        logger.info(f"[SMS:L] 已释放号码 id={activation_id}, released={released}")
        _ACQUIRED_AT.pop(activation_id, None)
        return data
    finally:
        if own_http:
            http.close()


def release_l_numbers(ids: list[str], http: CurlSession | None = None) -> dict:
    """批量释放 L 号码，供工具/后续批处理复用。"""
    ids = [str(x or "").strip() for x in (ids or []) if str(x or "").strip()]
    if not ids:
        raise SmsProviderError("L release 缺少 ids")
    own_http = http is None
    http = http or _http()
    try:
        data = _post_l_json(http, "/api/admin/l/release", {"ids": ids})
        released = data.get("released", data.get("updated", 0)) if isinstance(data, dict) else 0
        failed = data.get("failed") if isinstance(data, dict) else []
        logger.info(f"[SMS:L] 批量释放号码完成 released={released}, failed={len(failed) if isinstance(failed, list) else 0}")
        for activation_id in ids:
            _ACQUIRED_AT.pop(activation_id, None)
        return data
    finally:
        if own_http:
            http.close()


def _normalize_phone_digits(value: str) -> str:
    """把平台返回/配置的号码片段规范化为纯数字，避免 +-849... 这类非法 E.164。"""
    return "".join(ch for ch in str(value or "").strip() if ch.isdigit())


def _normalize_l_phone(phone: str) -> str:
    phone = _normalize_phone_digits(phone)
    prefix = _normalize_phone_digits(getattr(_cfg, "L_PHONE_PREFIX", ""))
    if prefix and phone and not phone.startswith(prefix):
        return f"{prefix}{phone}"
    return phone


def _normalize_h_phone(phone: str) -> str:
    phone = _normalize_phone_digits(phone)
    prefix = _normalize_phone_digits(getattr(_cfg, "H_PHONE_PREFIX", ""))
    if prefix and phone and not phone.startswith(prefix):
        return f"{prefix}{phone}"
    return phone


def _h_phone_acquire_mode() -> str:
    """
    H 取号模式：
      - reusable/reuse/prefer_reuse：优先复用，调用 /api/admin/h/take-reusable-phone
      - new/fresh/always_new：每次取新号，调用 /api/admin/h/take-phone
    """
    raw = str(getattr(_cfg, "H_PHONE_ACQUIRE_MODE", "reusable") or "reusable").strip().lower()
    if raw in ("new", "fresh", "always_new", "take_phone", "take-phone", "每次取新号", "新号"):
        return "new"
    return "reusable"


# ============================================================
# 取号
# ============================================================

def acquire_number(
    http: CurlSession | None = None,
    service: str | None = None,
    country: str | None = None,
) -> tuple[str, str]:
    """
    取一个手机号（getNumber）。

    Returns:
        (activation_id, phone_number) —— phone_number 不带 + 前缀（如 16195366483）

    Raises:
        SmsNoNumbersError / SmsNoBalanceError / SmsProviderError
    """
    from core.task_control import check_stop_requested
    check_stop_requested()
    own_http = http is None
    http = http or _http()
    try:
        provider = _provider()
        if provider == "local":
            from core import local_sms_pool
            number = local_sms_pool.acquire()
            if number is None:
                raise SmsNoNumbersError("本地号码池暂无可用号码（NO_NUMBERS）")
            return number
        raw_country = country or _cfg.SMS_COUNTRY
        # H 的显式空值表示不限国家，不能回退到已配置的国家。
        if provider == "h" and country is not None:
            raw_country = country
        raw_country = str(raw_country or "")
        countries = list(dict.fromkeys(item.strip() for item in raw_country.replace("，", ",").split(",") if item.strip()))
        if not countries and raw_country.strip():
            raise SmsProviderError("接码国家列表至少需要一个有效国家代码")
        if len(countries) > 1:
            if provider in ("l", "h") and _normalize_phone_digits(getattr(_cfg, f"{provider.upper()}_PHONE_PREFIX", "")):
                raise SmsProviderError(f"多国家取号请清空 {provider.upper()}_PHONE_PREFIX，并确保接口返回含国家码的完整手机号")
            country = random.choice(countries)
            logger.info("[SMS:%s] 本次随机取号国家：%s", provider, country)
        else:
            country = countries[0] if countries else ""

        if provider == "tiger":
            service_code = str(service or _cfg.SMS_SERVICE).strip()
            if service_code.lower() in ("openai", "chatgpt"):
                service_code = "dr"
            params = {"action": "getNumberV2", "service": service_code,
                      "country": country}
            max_price = str(_cfg.SMS_MAX_PRICE if _cfg.SMS_MAX_PRICE is not None else "").strip()
            if max_price:
                try:
                    price = Decimal(max_price)
                except InvalidOperation:
                    raise SmsProviderError("Tiger SMS 购买最高单价必须是大于 0 的有效数字（USD）") from None
                if not price.is_finite() or price <= 0:
                    raise SmsProviderError("Tiger SMS 购买最高单价必须是大于 0 的有效数字（USD）")
                params["maxPrice"] = max_price
            data = _request_tiger(http, params)
            if not isinstance(data, dict):
                raise SmsProviderError("Tiger SMS getNumberV2 响应格式异常")
            activation_id = str(data.get("activationId") or "").strip()
            phone = str(data.get("phoneNumber") or "").strip().removeprefix("+")
            if not activation_id or not phone.isascii() or not phone.isdigit():
                raise SmsProviderError("Tiger SMS getNumberV2 响应缺少有效 ID/号码")
            _ACQUIRED_AT[activation_id] = time.time()
            return activation_id, phone

        if provider == "smsbower":
            params, text = _request_smsbower_number(http, _smsbower_number_params(service, country))
            if params["action"] == "getNumberV2":
                try:
                    data = json.loads(text)
                except Exception:
                    data = None
                if isinstance(data, dict):
                    activation_id = str(data.get("activationId") or data.get("id") or "").strip()
                    phone = str(data.get("phoneNumber") or data.get("phone") or "").strip()
                    if activation_id and phone:
                        _ACQUIRED_AT[activation_id] = time.time()
                        return activation_id, phone
                raise SmsProviderError(f"SMSBower getNumberV2 响应格式异常：{text[:200]}")
            if not text.startswith("ACCESS_NUMBER:"):
                raise SmsProviderError(f"SMSBower getNumber 非预期响应：{text[:200]}")
            parts = text.split(":", 2)
            if len(parts) < 3:
                raise SmsProviderError(f"SMSBower getNumber 响应格式异常：{text[:200]}")
            activation_id, phone = parts[1].strip(), parts[2].strip()
            _ACQUIRED_AT[activation_id] = time.time()
            return activation_id, phone

        if provider == "l":
            payload = {
                "service": service or _cfg.SMS_SERVICE,
                "country": country,
            }
            if _cfg.SMS_MAX_PRICE:
                payload["maxPrice"] = _cfg.SMS_MAX_PRICE

            data = _post_l_json(http, "/api/admin/l/take-phone", payload)
            item = data.get("item") or {}
            activation_id = str(item.get("id") or "").strip()
            raw_phone = str(item.get("phone") or "")
            raw_prefix = str(getattr(_cfg, "L_PHONE_PREFIX", "") or "")
            phone = _normalize_l_phone(raw_phone)
            if raw_phone.strip() != phone or raw_prefix.strip():
                logger.info(
                    f"[SMS:L] 号码规范化：raw_phone={raw_phone!r}, "
                    f"prefix={raw_prefix!r}, normalized=+{phone}"
                )
            if not activation_id or not phone:
                raise SmsProviderError(f"L take-phone 响应缺少 item.id/item.phone：{str(data)[:200]}")
            _ACQUIRED_AT[activation_id] = time.time()
            logger.info(f"[SMS:L] 取号成功：id={activation_id}, phone=+{phone}")
            return activation_id, phone

        if provider == "h":
            # H_API 使用 projectId + country；统一复用 SMS_SERVICE / SMS_COUNTRY，
            # 避免接码平台之间出现重复的“服务/国家”配置。
            project_id = str(service or _cfg.SMS_SERVICE).strip()
            h_country = country
            if not project_id:
                raise SmsProviderError("H projectId 不能为空：请填写 SMS_SERVICE")
            payload = {
                "projectId": project_id,
                "country": h_country,
            }
            max_price = _h_max_price(_cfg.SMS_MAX_PRICE)
            if max_price:
                payload["maxPrice"] = max_price
            mode = _h_phone_acquire_mode()
            api_path = "/api/admin/h/take-phone" if mode == "new" else "/api/admin/h/take-reusable-phone"
            data = _post_h_json(http, api_path, payload)
            item = data.get("item") or {}
            activation_id = str(item.get("id") or "").strip()
            raw_phone = str(item.get("phone") or "")
            raw_prefix = str(getattr(_cfg, "H_PHONE_PREFIX", "") or "") if h_country else ""
            # 随机国家返回完整国际号码，不能拼接另一个固定国家的前缀。
            phone = _normalize_h_phone(raw_phone) if h_country else _normalize_phone_digits(raw_phone)
            if raw_phone.strip() != phone or raw_prefix.strip():
                logger.info(
                    f"[SMS:H] 号码规范化：raw_phone={raw_phone!r}, "
                    f"prefix={raw_prefix!r}, normalized=+{phone}"
                )
            if not activation_id or not phone:
                raise SmsProviderError(f"H {api_path.rsplit('/', 1)[-1]} 响应缺少 item.id/item.phone：{str(data)[:200]}")
            _ACQUIRED_AT[activation_id] = time.time()
            logger.info(
                f"[SMS:H] 取号成功：mode={mode}, api={api_path}, id={activation_id}, phone=+{phone}, "
                f"reused={bool(data.get('reused'))}, duplicate={bool(data.get('duplicate'))}"
            )
            return activation_id, phone

        params = {
            "action": "getNumber",
            "service": service or _cfg.SMS_SERVICE,
            "country": country,
        }
        if _cfg.SMS_MAX_PRICE:
            params["maxPrice"] = _cfg.SMS_MAX_PRICE

        text = _request_grizzly(http, params)
        # 成功格式：ACCESS_NUMBER:激活ID:号码
        if not text.startswith("ACCESS_NUMBER:"):
            raise SmsProviderError(f"getNumber 非预期响应：{text[:200]}")
        parts = text.split(":")
        if len(parts) < 3:
            raise SmsProviderError(f"getNumber 响应格式异常：{text[:200]}")
        activation_id = parts[1].strip()
        phone = parts[2].strip()
        _ACQUIRED_AT[activation_id] = time.time()
        logger.info(f"[SMS] 取号成功：activation_id={activation_id}, phone=+{phone}")
        return activation_id, phone
    finally:
        if own_http:
            http.close()


# ============================================================
# 取短信验证码
# ============================================================

def wait_for_sms_code(
    activation_id: str,
    http: CurlSession | None = None,
    max_wait: float | None = None,
    poll_interval: int | None = None,
    *,
    on_poll: Callable[[float], None] | None = None,
    exclude_codes: set[str] | None = None,
) -> str:
    """
    轮询 getStatus 直到拿到短信验证码。
    on_poll 仅由显式调用方启用；exclude_codes 用于同号重试，跳过已提交验证码。

    Returns:
        验证码字符串

    Raises:
        SmsCodeTimeout —— 超时没收到（上层可换号重试）
        SmsProviderError —— 激活被取消等
    """
    from core.task_control import sleep as _task_sleep
    own_http = http is None
    http = http or _http()
    started = time.monotonic()
    deadline = started + (max_wait or _cfg.SMS_CODE_WAIT)
    interval = poll_interval or _cfg.SMS_POLL_INTERVAL
    try:
        provider = "local" if activation_id.startswith("local:") else _provider()
        total_wait = max_wait or _cfg.SMS_CODE_WAIT
        logger.info(f"[SMS] 等待短信验证码 activation_id={activation_id}，最长 {total_wait}s...")
        round_no = 0
        local_failures = 0
        last_local_error = ""
        while time.monotonic() < deadline:
            try:
                from core.registration_service import check_stop_requested
                check_stop_requested()
            except ImportError:
                pass
            if on_poll is not None:
                on_poll(max(0.0, time.monotonic() - started))
                if time.monotonic() >= deadline:
                    break
            round_no += 1
            elapsed = max(0, int(total_wait - max(0, deadline - time.monotonic())))
            remaining_before = max(0, int(deadline - time.monotonic()))
            logger.info(
                f"[SMS] 第 {round_no} 轮获取验证码 activation_id={activation_id}，"
                f"已等 {elapsed}s，剩余约 {remaining_before}s"
            )
            if provider == "local":
                try:
                    code = _fetch_local_code(activation_id, http, deadline=deadline)
                except SmsCodeTimeout:
                    break
                except _LocalSmsTransientError as exc:
                    local_failures += 1
                    last_local_error = str(exc)
                    if local_failures >= 3:
                        record_failure(activation_id, last_local_error)
                        raise SmsProviderError(last_local_error) from None
                    _task_sleep(min(2 ** (local_failures - 1), max(0, deadline - time.monotonic())))
                    continue
                if time.monotonic() >= deadline:
                    break
                local_failures = 0
                last_local_error = ""
                if code and code not in (exclude_codes or ()):
                    return code
                _task_sleep(min(interval, max(0, deadline - time.monotonic())))
                continue

            if provider == "l":
                data = _post_l_json(http, "/api/admin/l/fetch-code", {"id": activation_id})
                code = str(data.get("code") or "").strip()
                raw = str(data.get("raw") or "").strip()
                status = str((data.get("item") or {}).get("status") or "").strip()
                if code and code not in (exclude_codes or ()):
                    logger.info(f"[SMS:L] 第 {round_no} 轮收到验证码：{code}")
                    return code
                remaining = max(0, int(deadline - time.monotonic()))
                logger.info(
                    f"[SMS:L] 第 {round_no} 轮未收到验证码，状态={status or raw or 'WAIT'}，"
                    f"{interval}s 后重试（剩余 {remaining}s）"
                )
                _task_sleep(interval)
                continue

            if provider == "h":
                data = _post_h_json(http, "/api/admin/h/fetch-code", {"id": activation_id})
                code = str(data.get("code") or "").strip()
                raw = str(data.get("raw") or "").strip()
                status = str((data.get("item") or {}).get("status") or "").strip()
                if code and code not in (exclude_codes or ()):
                    logger.info(f"[SMS:H] 第 {round_no} 轮收到验证码：{code}")
                    return code
                remaining = max(0, int(deadline - time.monotonic()))
                logger.info(
                    f"[SMS:H] 第 {round_no} 轮未收到验证码，状态={status or raw or 'WAIT'}，"
                    f"{interval}s 后重试（剩余 {remaining}s）"
                )
                _task_sleep(interval)
                continue

            if provider == "tiger":
                data = _request_tiger(http, {"action": "getStatusV2", "id": activation_id})
                if not isinstance(data, dict) or type(data.get("verificationType")) is not int or data["verificationType"] not in (0, 1):
                    raise SmsProviderError("Tiger SMS getStatusV2 响应格式异常")
                sms = data.get("sms")
                if data["verificationType"] == 1:
                    if not isinstance(sms, dict) or not str(sms.get("code") or "").strip():
                        raise SmsProviderError("Tiger SMS getStatusV2 短信响应缺少验证码")
                    code = str(sms["code"]).strip()
                    if code not in (exclude_codes or ()):
                        return code
                _task_sleep(interval)
                continue

            if provider == "smsbower":
                text = _request_smsbower(http, {"action": "getStatus", "id": activation_id})
                if text.startswith("STATUS_OK:"):
                    code = text.split(":", 1)[1].strip().strip("'")
                    if code and code not in (exclude_codes or ()):
                        return code
                if text == "STATUS_CANCEL":
                    raise SmsProviderError("SMSBower 激活已被取消（STATUS_CANCEL）")
                _task_sleep(interval)
                continue

            text = _request_grizzly(http, {"action": "getStatus", "id": activation_id})

            if text.startswith("STATUS_OK:"):
                code = text.split(":", 1)[1].strip()
                if code and code not in (exclude_codes or ()):
                    logger.info(f"[SMS] 第 {round_no} 轮收到验证码：{code}")
                    return code
            if text == "STATUS_CANCEL":
                raise SmsProviderError("激活已被取消（STATUS_CANCEL）")
            # STATUS_WAIT_CODE / STATUS_WAIT_RETRY:* / STATUS_WAIT_RESEND → 继续等
            remaining = max(0, int(deadline - time.monotonic()))
            logger.info(f"[SMS] 第 {round_no} 轮未收到验证码，状态={text}，{interval}s 后重试（剩余 {remaining}s）")
            _task_sleep(interval)

        record_failure(activation_id, "等待短信验证码超时" + (f"；最后错误：{last_local_error}" if last_local_error else ""))
        raise SmsCodeTimeout(f"等待短信超时（>{total_wait}s），activation_id={activation_id}")
    finally:
        if own_http:
            http.close()


# ============================================================
# 改状态
# ============================================================

def set_status(activation_id: str, status: int, http: CurlSession | None = None) -> str:
    """
    设置激活状态（setStatus）。
        1 = 号码已就绪（短信已发出）
        3 = 等下一条短信（重发）
        6 = 完成激活
        8 = 取消激活
    """
    if activation_id.startswith("local:"):
        if int(status) == 8:
            record_failure(activation_id, "号码验证取消或中断")
        return "OK"
    own_http = http is None
    http = http or _http()
    try:
        if _provider() in ("l", "h"):
            logger.debug("[SMS:%s] 本地平台不使用 handler_api 状态设置 id=%s status=%s", _provider(), activation_id, status)
            return "OK"
        if _provider() == "tiger":
            data = _request_tiger(http, {"action": "setStatusV2", "status": str(status), "id": activation_id})
            if not isinstance(data, dict) or data.get("status") != "success":
                raise SmsProviderError("Tiger SMS setStatusV2 非预期响应")
            # 保持公共 set_status() 的字符串返回契约，调用方无需跟着平台版本改动。
            return "OK"
        if _provider() == "smsbower":
            if int(status) == 1:
                return "OK"
            return _request_smsbower(http, {"action": "setStatus", "status": str(status), "id": activation_id})
        return _request_grizzly(http, {"action": "setStatus", "status": str(status), "id": activation_id})
    finally:
        if own_http:
            http.close()


def complete(activation_id: str, http: CurlSession | None = None) -> None:
    """标记激活完成（status=6）。失败只告警不抛，避免影响主流程。"""
    if activation_id.startswith("local:"):
        return
    if _provider() == "l":
        logger.info(f"[SMS:L] 已完成 id={activation_id}")
        _ACQUIRED_AT.pop(activation_id, None)
        return
    if _provider() == "h":
        # H 成功 fetch-code 后后台会自动按多次收码策略重取；这里不 release。
        logger.info(f"[SMS:H] 已完成 id={activation_id}")
        _ACQUIRED_AT.pop(activation_id, None)
        return
    if _provider() == "smsbower":
        try:
            set_status(activation_id, 6, http=http)
        except Exception as exc:
            logger.warning(f"[SMSBower] 标记完成失败（不影响结果）：{exc}")
        finally:
            _ACQUIRED_AT.pop(activation_id, None)
        return
    try:
        set_status(activation_id, 6, http=http)
        logger.info(f"[SMS] 已标记完成 activation_id={activation_id}")
        _ACQUIRED_AT.pop(activation_id, None)
    except Exception as exc:
        logger.warning(f"[SMS] 标记完成失败（不影响结果）：{exc}")


def _do_cancel_sync(activation_id: str, http_factory) -> None:
    """实际的同步取消逻辑：等够 2 分钟限制 → 发请求 → 失败重试一次。"""
    acquired_at = _ACQUIRED_AT.get(activation_id)
    if acquired_at is not None:
        elapsed = time.time() - acquired_at
        if elapsed < _MIN_CANCEL_DELAY:
            wait = _MIN_CANCEL_DELAY - elapsed
            logger.info(
                f"[SMS] 取消等待 GrizzlySMS 2 分钟限制：activation_id={activation_id}，"
                f"还需等 {wait:.0f}s..."
            )
            time.sleep(wait)

    # 后台线程不能复用外部 http session（curl_cffi 非线程安全），自己建一个
    http = http_factory()
    try:
        for attempt in range(1, 3):
            try:
                set_status(activation_id, 8, http=http)
                logger.info(f"[SMS] 已取消 activation_id={activation_id}")
                _ACQUIRED_AT.pop(activation_id, None)
                return
            except Exception as exc:
                if attempt == 1:
                    logger.warning(f"[SMS] 取消失败（{exc}），5s 后重试...")
                    time.sleep(5)
                else:
                    logger.warning(
                        f"[SMS] 取消最终失败（不影响结果，需到平台手动取消）：activation_id={activation_id}, {exc}"
                    )
    finally:
        try:
            http.close()
        except Exception:
            pass


def _cancel_tiger_sync(activation_id: str, base: str, api_key: str) -> None:
    """独立 session/配置快照；按 V2 EARLY_CANCEL_DENIED.info 调整等待时间。"""
    http = _http()
    started = time.time()
    try:
        for attempt in range(3):
            try:
                logger.info("[Tiger SMS] 请求取消号码 id=%s，第 %s/3 次", activation_id, attempt + 1)
                data = _request_tiger(http, {"action": "setStatusV2", "status": "8", "id": activation_id},
                                      base=base, api_key=api_key)
                if not isinstance(data, dict) or data.get("status") != "success":
                    raise SmsProviderError("Tiger SMS setStatusV2 未确认取消成功")
                _ACQUIRED_AT.pop(activation_id, None)
                logger.info("[Tiger SMS] 号码取消成功 id=%s", activation_id)
                return
            except _TigerApiError as exc:
                if exc.code == "EARLY_CANCEL_DENIED" and attempt < 2:
                    try:
                        minimum = float(exc.info.get("minActivationTime", _MIN_CANCEL_DELAY))
                    except (TypeError, ValueError, OverflowError):
                        minimum = _MIN_CANCEL_DELAY
                    if not math.isfinite(minimum) or minimum < 0:
                        minimum = _MIN_CANCEL_DELAY
                    acquired_at = _ACQUIRED_AT.get(activation_id, started)
                    wait = max(1, minimum - max(0, time.time() - acquired_at) + 1)
                    logger.info("[Tiger SMS] 平台暂不允许取消，%.0fs 后重试 id=%s", wait, activation_id)
                    time.sleep(wait)
                    continue
                # SMS_RECEIVED 表示号码仍然有效，不能当作取消成功或已退款。
                logger.warning("[Tiger SMS] 取消失败，保留激活记录：id=%s, %s", activation_id, exc)
                return
    except Exception as exc:
        logger.warning("[Tiger SMS] 取消请求失败：id=%s, %s", activation_id, exc)
    finally:
        http.close()


def cancel(activation_id: str, http: CurlSession | None = None, background: bool = True) -> None:
    """
    取消激活（status=8），释放号码避免白扣费。

    GrizzlySMS 规则：号码取出后约 2 分钟内不允许取消。本函数默认 background=True，
    把"等 2 分钟+取消"放到后台守护线程里执行，主流程立刻返回继续走（如换下一个号），
    避免被这 2 分钟阻塞。

    background=False 时同步等够时间再返回（少数场景需要确认取消完成时用）。

    失败只告警不抛，不影响主流程。
    """
    if activation_id.startswith("local:"):
        record_failure(activation_id, "号码验证取消或中断")
        return
    if _provider() == "tiger":
        args = (activation_id, _cfg.TIGER_SMS_API_BASE, _cfg.TIGER_SMS_API_KEY)
        if background:
            logger.info("[Tiger SMS] 已提交后台取消 id=%s", activation_id)
            threading.Thread(target=_cancel_tiger_sync, args=args,
                             name=f"tiger-cancel-{activation_id}", daemon=True).start()
        else:
            _cancel_tiger_sync(*args)
        return
    if _provider() == "l":
        try:
            _release_l_number(activation_id, http=http)
        except Exception as exc:
            logger.warning(f"[SMS:L] 释放号码失败（不影响主流程）：id={activation_id}, {type(exc).__name__}: {exc}")
            _ACQUIRED_AT.pop(activation_id, None)
        return
    if _provider() == "h":
        try:
            _release_h_number(activation_id, http=http)
        except Exception as exc:
            logger.warning(f"[SMS:H] 释放号码失败（不影响主流程）：id={activation_id}, {type(exc).__name__}: {exc}")
            _ACQUIRED_AT.pop(activation_id, None)
        return
    if _provider() == "smsbower":
        try:
            set_status(activation_id, 8, http=http)
        except Exception as exc:
            logger.warning(f"[SMSBower] 释放号码失败（不影响主流程）：{exc}")
        finally:
            _ACQUIRED_AT.pop(activation_id, None)
        return

    if not background:
        _do_cancel_sync(activation_id, _http)
        return

    t = threading.Thread(
        target=_do_cancel_sync,
        args=(activation_id, _http),
        name=f"sms-cancel-{activation_id}",
        daemon=True,
    )
    t.start()
    logger.debug(f"[SMS] 取消任务已派后台：activation_id={activation_id}")


def record_failure(activation_id: str, reason: str) -> None:
    """只记录本地号池失败，不改变现有供应商的行为。"""
    if activation_id and activation_id.startswith("local:"):
        from core import local_sms_pool
        local_sms_pool.fail(activation_id, reason)


def _fetch_local_code(activation_id: str, http, *, deadline: float) -> str:
    from core import local_sms_pool
    try:
        url = local_sms_pool.get_url(activation_id)
    except ValueError as exc:
        raise SmsProviderError(str(exc)) from None
    remaining = deadline - time.monotonic()
    timeout = min(_cfg.SMS_REQUEST_TIMEOUT, remaining)
    # curl 会把不足 1ms 的 timeout 截为 0（无限等待）。
    if timeout < 0.001:
        raise SmsCodeTimeout("等待短信验证码超时")
    try:
        response = http.get(url, allow_redirects=False, timeout=timeout)
    except (ConnectionError, TimeoutError, CurlConnectionError, CurlTimeout):
        raise _LocalSmsTransientError("本地短信接口暂时无法连接或请求超时") from None
    except Exception:
        reason = "本地短信接口请求失败"
        record_failure(activation_id, reason)
        raise SmsProviderError(reason) from None
    if response.status_code in (408, 429) or 500 <= response.status_code <= 599:
        raise _LocalSmsTransientError(f"本地短信接口暂时不可用：HTTP {response.status_code}")
    if response.status_code != 200:
        reason = f"本地短信接口 HTTP {response.status_code}"
        record_failure(activation_id, reason)
        raise SmsProviderError(reason)
    text = (response.text or "").strip()
    try:
        data = json.loads(text)
    except ValueError:
        data = text
    if isinstance(data, dict) and (data.get('success') is False or data.get('status') in ('error', 'failed')):
        reason = "本地短信接口返回错误"
        record_failure(activation_id, reason)
        raise SmsProviderError(reason)
    return _extract_local_code(data)


def _extract_local_code(payload, depth=0) -> str:
    if depth > 4:
        return ""
    if isinstance(payload, dict):
        # 只检查约定的短信字段，不扫描时间戳、手机号或状态码。
        for key in ('data', 'code', 'sms', 'text', 'content', 'message', 'msg'):
            code = _extract_local_code(payload.get(key), depth + 1)
            if code:
                return code
        return ""
    if isinstance(payload, bool) or not isinstance(payload, (str, int)):
        return ""
    match = re.search(r'(?<![0-9])([0-9]{6})(?![0-9])', str(payload))
    return match.group(1) if match else ""
