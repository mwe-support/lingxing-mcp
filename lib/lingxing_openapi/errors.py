"""Shared LingXing error types and hints."""

from __future__ import annotations

import math
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator


def hint_for_business_error(code: Any, message: str, endpoint: str | None = None) -> str | None:
    text = str(message or "").strip()
    endpoint_text = str(endpoint or "").strip()
    code_text = str(code or "").strip()
    combined = f"{code_text} {text} {endpoint_text}".lower()

    if "403" in combined or "授权失效" in text or "权限" in text:
        return "请检查领星开放平台授权有效期、接口权限范围，以及调用 IP 是否在白名单内。"
    if "sign" in combined or "签名" in text:
        return "请检查 sign 生成规则、请求参数排序和 appId AES key 长度。"
    if "timeout" in combined or "超时" in text:
        return "请稍后重试，并确认当前网络是否能访问 openapi.lingxing.com。"
    if "network" in combined or "网络" in text:
        return "请检查当前机器网络、DNS 和 HTTPS 访问能力。"
    return None


class LingxingClientError(RuntimeError):
    """Base LingXing client error with structured metadata."""

    def __init__(
        self,
        message: str,
        *,
        endpoint: str | None = None,
        code: Any = None,
        hint: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.message = str(message)
        self.endpoint = endpoint
        self.code = code
        self.hint = hint
        self.details = details or {}
        super().__init__(self.__str__())

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "message": self.message,
        }
        if self.endpoint:
            payload["endpoint"] = self.endpoint
        if self.code not in (None, ""):
            payload["code"] = self.code
        if self.hint:
            payload["hint"] = self.hint
        if self.details:
            payload["details"] = self.details
        return payload

    def __str__(self) -> str:
        parts = []
        if self.endpoint:
            parts.append(self.endpoint)
        if self.code not in (None, ""):
            parts.append(f"code={self.code}")
        parts.append(self.message)
        if self.hint:
            parts.append(f"hint={self.hint}")
        return " | ".join(parts)


class LingxingConfigError(LingxingClientError):
    """Configuration error such as missing environment variables."""


class LingxingTransportError(LingxingClientError):
    """HTTP/network layer error."""


class LingxingSignError(LingxingClientError):
    """Signature generation error."""


class LingxingRequestError(LingxingClientError):
    """Business-level request error returned by LingXing."""


_SCOPED_ERROR_VIEW: ContextVar[bool] = ContextVar("lingxing_scoped_error_view", default=False)
_SAFE_ERROR_MESSAGES = {
    "erp_uid_unbound": "当前账号未绑定领星 ERP UID。",
    "erp_account_unavailable": "ERP 账号不可用或无法确认。",
    "erp_scope_unavailable": "ERP 权限尚未刷新或已过期，暂不能访问。",
    "fbm_order_denied": "当前成员无权使用亚马逊自发货订单工具。",
    "fbm_order_invalid": "亚马逊自发货订单参数或引用无效。",
    "fbm_order_unverified": "无法验证亚马逊自发货订单的店铺归属或响应格式。",
    "fbm_order_page_changed": "上游分页已变化，请缩短时间范围并从首页重查。",
    "fbm_order_scope_limit": "查询范围超出续页限制，请指定店铺或缩短日期。",
    "fbm_reconciliation_limit": "原生 FBM 核对已达请求上限，未返回部分结果。可减小每页条数；单笔仍超限请在 ERP 核对。",
    "erp_scope_changed": "ERP 权限在调用期间收窄，已停止请求或返回。",
    "local_rate_limit_timeout": "领星请求正在限流，请稍后重试。",
    "request_budget_exceeded": "领星请求超时，请稍后重试。",
    "ad_scope_token_pending": "领星广告授权暂不可用，请稍后重试。",
    "finance_settlement_denied": "结算利润工具不可用，或当前账号没有指定店铺的权限。",
    "finance_settlement_invalid": "结算利润查询参数无效。",
    "finance_settlement_unverified": "结算利润响应范围或格式无法确认。",
    "finance_orders_incomplete": "订单结算明细不完整或范围无法确认，请重新查询。",
    "finance_orders_busy": "已有导出任务或队列暂满，请稍后再试。",
    "finance_orders_limit": "导出超过配置上限，请缩小日期或店铺范围。",
}


@contextmanager
def scoped_erp_error_view() -> Iterator[None]:
    token = _SCOPED_ERROR_VIEW.set(True)
    try:
        yield
    finally:
        _SCOPED_ERROR_VIEW.reset(token)


def safe_erp_error_code(code: Any) -> int | str | None:
    if type(code) is int and 0 < code < 100_000_000:
        return code
    if isinstance(code, str) and (
        code in _SAFE_ERROR_MESSAGES or (0 < len(code) <= 8 and code.isascii() and code.isdecimal())
    ):
        return code
    return None


def public_erp_error(exc: Exception, *, scoped: bool | None = None) -> dict[str, Any]:
    if not (scoped if scoped is not None else _SCOPED_ERROR_VIEW.get()):
        return exc.to_dict() if isinstance(exc, LingxingClientError) else {"message": str(exc)}

    code = safe_erp_error_code(exc.code) if isinstance(exc, LingxingClientError) else None
    error: dict[str, Any] = {"code": "upstream_error", "message": "领星接口请求失败，请稍后重试或凭请求审计 ID 联系管理员。"}
    if isinstance(exc, LingxingConfigError):
        error = {"code": "scoped_request_invalid", "message": "请求未通过校验，请检查工具参数和账号授权。"}
    if isinstance(code, str) and code in _SAFE_ERROR_MESSAGES:
        error = {"code": code, "message": _SAFE_ERROR_MESSAGES[code]}
    elif code is not None:
        error["code"] = code

    retry_after = exc.details.get("retry_after_seconds") if isinstance(exc, LingxingClientError) else None
    if (
        (type(retry_after) is int and 0 <= retry_after <= 2**53)
        or (type(retry_after) is float and math.isfinite(retry_after) and retry_after >= 0)
    ):
        error["details"] = {"retry_after_seconds": retry_after}
    return error

