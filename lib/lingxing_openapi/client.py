"""Shared LingXing OpenAPI client with token caching and official signing."""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import math
import os
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from typing import Any, Callable, Iterator
import zipfile

from .errors import (
    LingxingClientError,
    LingxingConfigError,
    LingxingRequestError,
    LingxingSignError,
    LingxingTransportError,
    hint_for_business_error,
)


DEFAULT_TOKEN_CACHE = Path("runtime/lingxing/token_cache.json")
AUTH_BASE_URL = "https://openapi.lingxing.com"
DOC_BASE_URL = "https://apidoc.lingxing.com"
SUCCESS_CODES = {0, "0", 1, "1", 200, "200"}


@dataclass(frozen=True)
class RateLimitRule:
    rate_per_second: float
    burst: int
    source: str = "default"


KNOWN_RATE_LIMIT_RULES: dict[str, RateLimitRule] = {
    # Capacity-1 endpoints in the current production allowlist.
    "/erp/sc/data/account/lists": RateLimitRule(1.0, 1, "openapi_docs"),
    "/erp/sc/data/seller/lists": RateLimitRule(1.0, 1, "openapi_docs"),
    "/erp/sc/data/seller/allMarketplace": RateLimitRule(1.0, 1, "openapi_docs"),
    "/erp/sc/data/mws/orders": RateLimitRule(1.0, 1, "openapi_docs"),
    "/erp/sc/data/mws/orderDetail": RateLimitRule(1.0, 1, "openapi_docs"),
    "/erp/sc/routing/order/Order/getOrderList": RateLimitRule(1.0, 1, "openapi_docs"),
    "/erp/sc/routing/order/Order/getOrderDetail": RateLimitRule(1.0, 1, "openapi_docs"),
    "/erp/sc/data/fba_report/shipmentList": RateLimitRule(1.0, 1, "openapi_docs"),
    "/erp/sc/data/fba_report/receivedInventory": RateLimitRule(1.0, 1, "openapi_docs"),
    "/erp/sc/routing/fba/shipment/boxInfo": RateLimitRule(1.0, 1, "openapi_docs"),
    "/amzStaServer/openapi/inbound-shipment/shipmentDetailList": RateLimitRule(1.0, 1, "openapi_docs"),
    "/amzStaServer/openapi/inbound-shipment/listShipmentBoxes": RateLimitRule(1.0, 1, "openapi_docs"),
    "/order/amzod/api/orderList": RateLimitRule(1.0, 1, "openapi_docs"),
    "/order/amzod/api/orderDetails/productInformation": RateLimitRule(1.0, 1, "openapi_docs"),
    "/order/amzod/api/orderDetails/logisticsInformation": RateLimitRule(1.0, 1, "openapi_docs"),
    "/order/amzod/api/orderDetails/returnInformation": RateLimitRule(1.0, 1, "openapi_docs"),
    "/bd/productPerformance/openApi/asinList": RateLimitRule(1.0, 1, "openapi_docs"),
    "/basicOpen/finance/profitReport/order/transcation/list": RateLimitRule(1.0, 1, "openapi_docs"),
    "/basicOpen/finance/settlement/profitList": RateLimitRule(1.0, 1, "conservative"),
    "/pb/mp/shop/v2/getSellerList": RateLimitRule(1.0, 1, "conservative"),
    "/pb/mp/order/v2/list": RateLimitRule(10.0, 10, "openapi_docs"),
    "/basicOpen/openapi/salesOrder/multi-channel/list/transaction": RateLimitRule(1.0, 1, "openapi_docs"),
    # Official capacity is 10; retain the existing conservative production queue.
    "/basicOpen/baseData/account/list": RateLimitRule(1.0, 1, "conservative"),
    "/pb/openapi/newad/spNegativeTargetsOrKeywords": RateLimitRule(1.0, 1, "conservative"),
    "/pb/openapi/newad/hsaNegativeKeywords": RateLimitRule(1.0, 1, "conservative"),
    "/pb/openapi/newad/hsaNegativeTargets": RateLimitRule(1.0, 1, "conservative"),
    "/pb/openapi/newad/sdNegativeTargets": RateLimitRule(1.0, 1, "conservative"),
    "/basicOpen/adReport/manage/putSpCampaign": RateLimitRule(1.0, 1, "openapi_docs"),
    "/basicOpen/adReport/manage/putSpAdGroup": RateLimitRule(1.0, 1, "openapi_docs"),
    "/basicOpen/adReport/manage/putSpKeyword": RateLimitRule(1.0, 1, "openapi_docs"),
    "/basicOpen/adReport/manage/putSpTarget": RateLimitRule(1.0, 1, "openapi_docs"),
    "/basicOpen/adReport/manage/putSpProductAds": RateLimitRule(1.0, 1, "openapi_docs"),
    "/basicOpen/adReport/spTarget/addKeywords": RateLimitRule(1.0, 1, "openapi_docs"),
    "/basicOpen/adReport/spTarget/addNegativeKeywords": RateLimitRule(1.0, 1, "openapi_docs"),
    "/basicOpen/adReport/spTarget/addNegativeTargets": RateLimitRule(1.0, 1, "openapi_docs"),
    "/basicOpen/adReport/spTarget/archiveNegatives": RateLimitRule(1.0, 1, "openapi_docs"),
    # Capacity-10 endpoints in the current production allowlist.
    "/bd/profit/report/open/report/asin/list": RateLimitRule(10.0, 10, "openapi_docs"),
    "/erp/sc/data/mws_report/allOrders": RateLimitRule(10.0, 10, "openapi_docs"),
    "/pb/openapi/newad/apiLogStandard": RateLimitRule(10.0, 10, "openapi_docs"),
    "/erp/sc/data/mws_report/refundOrders": RateLimitRule(1.0, 1, "openapi_docs"),
    "/basicOpen/salesAnalysis/returnOrder/analysisLists": RateLimitRule(1.0, 1, "openapi_docs"),
    "/basicOpen/customerService/voiceOfBuyer/list": RateLimitRule(1.0, 1, "openapi_docs"),
    "/cost/center/api/settlement/report": RateLimitRule(3.0, 3, "openapi_docs"),
    "/erp/sc/routing/wms/order/wmsOrderList": RateLimitRule(1.0, 1, "openapi_docs"),
    # Production endpoints without local capacity docs use a conservative queue.
    "/basicOpen/openapi/storage/fbaWarehouseDetail": RateLimitRule(1.0, 1, "conservative"),
    "/erp/sc/routing/data/local_inventory/productList": RateLimitRule(1.0, 1, "conservative"),
}


_RATE_LIMIT_BUCKETS: dict[str, "_TokenBucket"] = {}
_RATE_LIMIT_BUCKETS_LOCK = threading.Lock()
_TOKEN_REFRESH_LOCK = threading.Lock()
_REQUEST_GUARD: ContextVar[Callable[[], object] | None] = ContextVar("lingxing_request_guard", default=None)
_REQUEST_DEADLINE: ContextVar[float | None] = ContextVar("lingxing_request_deadline", default=None)
_CACHE_TOKEN_ONLY: ContextVar[bool] = ContextVar("lingxing_cache_token_only", default=False)


@contextmanager
def openapi_request_guard(check: Callable[[], object]) -> Iterator[None]:
    token = _REQUEST_GUARD.set(check)
    try:
        yield
    finally:
        _REQUEST_GUARD.reset(token)


@contextmanager
def openapi_request_budget(seconds: float, *, cached_token_only: bool = False) -> Iterator[None]:
    deadline = time.monotonic() + seconds
    previous = _REQUEST_DEADLINE.get()
    token = _REQUEST_DEADLINE.set(min(previous, deadline) if previous is not None else deadline)
    cache_only = _CACHE_TOKEN_ONLY.set(cached_token_only or _CACHE_TOKEN_ONLY.get())
    try:
        yield
    finally:
        _CACHE_TOKEN_ONLY.reset(cache_only)
        _REQUEST_DEADLINE.reset(token)


def _request_timeout(endpoint: str, default: float) -> float:
    deadline = _REQUEST_DEADLINE.get()
    if deadline is None:
        return default
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise LingxingRequestError("领星请求超过本轮时间预算", endpoint=endpoint, code="request_budget_exceeded")
    return min(remaining, default)


def check_openapi_request_budget(endpoint: str) -> None:
    _request_timeout(endpoint, math.inf)


def _retry_after_seconds(value: str) -> float | None:
    try:
        delay = float(value) if value.isascii() and value.isdecimal() else parsedate_to_datetime(value).timestamp() - time.time()
    except (ValueError, OverflowError, OSError):
        return None
    return max(0.0, delay) if math.isfinite(delay) else None


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _normalize_endpoint(path: str) -> str:
    return f"/{str(path).lstrip('/')}"


def normalize_rate_limit_endpoint(path: str) -> str:
    """Return the canonical endpoint key used by local rate limiting."""
    return _normalize_endpoint(path)


def _parse_rate_limit_overrides(raw: str) -> dict[str, RateLimitRule]:
    rules: dict[str, RateLimitRule] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item or "=" not in item:
            continue
        endpoint, spec = item.split("=", 1)
        endpoint = _normalize_endpoint(endpoint.strip())
        parts = [part.strip() for part in spec.split(":", 1)]
        try:
            rate = float(parts[0])
            burst = int(parts[1]) if len(parts) > 1 and parts[1] else max(1, int(rate))
        except ValueError:
            continue
        rules[endpoint] = RateLimitRule(rate, max(1, burst), "env")
    return rules


def _rate_limit_rule_for_endpoint(endpoint: str) -> RateLimitRule:
    endpoint = _normalize_endpoint(endpoint)
    overrides = _parse_rate_limit_overrides(os.getenv("LINGXING_OPENAPI_RATE_LIMIT_OVERRIDES", ""))
    if endpoint in overrides:
        return overrides[endpoint]
    if endpoint in KNOWN_RATE_LIMIT_RULES:
        return KNOWN_RATE_LIMIT_RULES[endpoint]
    return RateLimitRule(
        _env_float("LINGXING_OPENAPI_RATE_LIMIT_DEFAULT_RPS", 1.0),
        max(1, _env_int("LINGXING_OPENAPI_RATE_LIMIT_DEFAULT_BURST", 1)),
        "default",
    )


def rate_limit_rule_for_endpoint(endpoint: str) -> RateLimitRule:
    """Return the effective rate-limit rule for an OpenAPI endpoint."""
    return _rate_limit_rule_for_endpoint(endpoint)


def rate_limit_runtime_settings() -> dict[str, Any]:
    """Return process runtime settings that affect local OpenAPI throttling."""
    return {
        "enabled": _env_bool("LINGXING_OPENAPI_RATE_LIMIT_ENABLED", True),
        "default_rate_per_second": _env_float("LINGXING_OPENAPI_RATE_LIMIT_DEFAULT_RPS", 1.0),
        "default_burst": max(1, _env_int("LINGXING_OPENAPI_RATE_LIMIT_DEFAULT_BURST", 1)),
        "wait_timeout_seconds": _env_float("LINGXING_OPENAPI_RATE_LIMIT_WAIT_TIMEOUT", 60.0),
        "override_count": len(_parse_rate_limit_overrides(os.getenv("LINGXING_OPENAPI_RATE_LIMIT_OVERRIDES", ""))),
    }


def rate_limit_policy_for_endpoint(endpoint: str) -> dict[str, Any]:
    """Return a machine-readable throttling policy for one endpoint."""
    normalized = _normalize_endpoint(endpoint)
    rule = _rate_limit_rule_for_endpoint(normalized)
    settings = rate_limit_runtime_settings()
    if not settings["enabled"]:
        guidance = "服务端本地限流当前关闭；客户端仍应避免并发打爆领星 OpenAPI。"
    elif rule.rate_per_second <= 1.0 and rule.burst <= 1:
        guidance = "该 endpoint 按 1 秒 1 次串行调用；客户端不要对同一 endpoint 并发。"
    else:
        guidance = f"该 endpoint 允许较高吞吐；客户端并发不应超过 burst={rule.burst}，长期速率不应超过 {rule.rate_per_second:g} req/s。"
    return {
        "endpoint": normalized,
        "rate_per_second": rule.rate_per_second,
        "burst": rule.burst,
        "source": rule.source,
        "enabled": settings["enabled"],
        "wait_timeout_seconds": settings["wait_timeout_seconds"],
        "client_guidance": guidance,
    }


class _TokenBucket:
    def __init__(self, rule: RateLimitRule) -> None:
        self.rate_per_second = max(0.0, float(rule.rate_per_second))
        self.capacity = max(1, int(rule.burst))
        self.tokens = float(self.capacity)
        self.updated_at = time.monotonic()
        self.blocked_until = self.updated_at
        self.condition = threading.Condition()

    def defer(self, seconds: float) -> None:
        with self.condition:
            self.blocked_until = max(self.blocked_until, time.monotonic() + seconds)
            self.condition.notify_all()

    def cooldown(self) -> float:
        with self.condition:
            return max(0.0, self.blocked_until - time.monotonic())

    def update(self, rule: RateLimitRule) -> None:
        with self.condition:
            self._refill(time.monotonic())
            self.rate_per_second = max(0.0, float(rule.rate_per_second))
            self.capacity = max(1, int(rule.burst))
            self.tokens = min(float(self.capacity), self.tokens)
            self.condition.notify_all()

    def _refill(self, now: float) -> None:
        if self.rate_per_second <= 0:
            self.updated_at = now
            return
        elapsed = max(0.0, now - self.updated_at)
        if elapsed:
            self.tokens = min(float(self.capacity), self.tokens + elapsed * self.rate_per_second)
            self.updated_at = now

    def acquire(self, timeout: float) -> float | None:
        if self.rate_per_second <= 0:
            return 0.0
        started_at = time.monotonic()
        deadline = started_at + timeout if timeout > 0 else started_at
        with self.condition:
            while True:
                now = time.monotonic()
                self._refill(now)
                cooldown = max(0.0, self.blocked_until - now)
                if not cooldown and self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return now - started_at
                remaining = deadline - now
                if remaining <= 0 or cooldown > remaining:
                    return None
                seconds_until_token = (1.0 - self.tokens) / self.rate_per_second
                self.condition.wait(min(remaining, max(0.01, seconds_until_token, cooldown)))


def _get_rate_limit_bucket(endpoint: str, rule: RateLimitRule) -> _TokenBucket:
    endpoint = _normalize_endpoint(endpoint)
    with _RATE_LIMIT_BUCKETS_LOCK:
        bucket = _RATE_LIMIT_BUCKETS.get(endpoint)
        if bucket is None:
            bucket = _TokenBucket(rule)
            _RATE_LIMIT_BUCKETS[endpoint] = bucket
        else:
            bucket.update(rule)
        return bucket


@dataclass
class TokenBundle:
    access_token: str
    refresh_token: str
    expires_at: int

    def is_valid(self, lead_seconds: int = 60) -> bool:
        return bool(self.access_token) and self.expires_at > int(time.time()) + lead_seconds


@dataclass
class PagedRows:
    rows: list[dict[str, Any]]
    page_count: int
    total: int | None
    next_token: str | None = None


@dataclass
class DownloadedFile:
    url: str
    final_url: str
    filename: str | None
    content_type: str | None
    content_encoding: str | None
    size: int
    parsed_format: str | None
    data: Any
    warnings: list[str]


@dataclass
class RawResponse:
    body: bytes
    headers: dict[str, str]
    final_url: str


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def extract_path_value(payload: Any, path: str | None) -> Any:
    if not path:
        return payload
    current = payload
    for part in path.split("."):
        if not part:
            continue
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


def _multipart_form_data(fields: dict[str, str]) -> tuple[bytes, str]:
    boundary = f"----LingxingBoundary{uuid.uuid4().hex}"
    lines: list[bytes] = []
    for name, value in fields.items():
        lines.append(f"--{boundary}".encode("utf-8"))
        disposition = f'Content-Disposition: form-data; name="{name}"'
        lines.append(disposition.encode("utf-8"))
        lines.append(b"")
        lines.append(str(value).encode("utf-8"))
    lines.append(f"--{boundary}--".encode("utf-8"))
    body = b"\r\n".join(lines) + b"\r\n"
    return body, f"multipart/form-data; boundary={boundary}"


def _stringify_sign_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, (dict, list)):
        return _json_dumps(value)
    return str(value)


def build_sign_payload(params: dict[str, Any]) -> str:
    pairs: list[str] = []
    for key in sorted(params.keys()):
        value = params[key]
        rendered = _stringify_sign_value(value)
        if rendered == "":
            continue
        pairs.append(f"{key}={rendered}")
    return "&".join(pairs)


def _run_openssl_aes_ecb(plaintext: str, key: str) -> str:
    key_bytes = key.encode("utf-8")
    if len(key_bytes) not in {16, 24, 32}:
        raise LingxingSignError("appId 不是合法的 AES key 长度（需要 16/24/32 字节）")
    command = [
        "openssl",
        "enc",
        f"-aes-{len(key_bytes) * 8}-ecb",
        "-K",
        key_bytes.hex(),
        "-nosalt",
        "-base64",
        "-A",
    ]
    result = subprocess.run(
        command,
        input=plaintext.encode("utf-8"),
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="ignore").strip()
        raise LingxingSignError(f"openssl 生成 sign 失败: {stderr or '未知错误'}")
    return result.stdout.decode("utf-8").strip()


def generate_sign(params: dict[str, Any], app_key: str) -> str:
    payload = build_sign_payload(params)
    md5_upper = hashlib.md5(payload.encode("utf-8")).hexdigest().upper()
    return _run_openssl_aes_ecb(md5_upper, app_key)


def env_or_raise(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise LingxingConfigError(f"缺少环境变量: {name}")
    return value


class LingxingOpenAPIClient:
    """Thin wrapper around LingXing OpenAPI."""

    def __init__(
        self,
        app_id: str | None = None,
        app_secret: str | None = None,
        token_cache_file: str | Path | None = None,
        base_url: str = AUTH_BASE_URL,
        timeout: int = 30,
    ) -> None:
        self.app_id = app_id or env_or_raise("LINGXING_APP_ID")
        self.app_secret = app_secret or env_or_raise("LINGXING_APP_SECRET")
        cache_path = token_cache_file or os.getenv("LINGXING_TOKEN_CACHE_FILE") or DEFAULT_TOKEN_CACHE
        self.token_cache_file = Path(cache_path)
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def get_cached_token(self) -> TokenBundle | None:
        if not self.token_cache_file.exists():
            return None
        try:
            payload = json.loads(self.token_cache_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        access_token = str(payload.get("access_token") or "")
        refresh_token = str(payload.get("refresh_token") or "")
        expires_at = int(payload.get("expires_at") or 0)
        if not access_token or not refresh_token or not expires_at:
            return None
        return TokenBundle(access_token=access_token, refresh_token=refresh_token, expires_at=expires_at)

    def _write_token_cache(self, bundle: TokenBundle) -> None:
        self.token_cache_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "access_token": bundle.access_token,
            "refresh_token": bundle.refresh_token,
            "expires_at": bundle.expires_at,
            "updated_at": int(time.time()),
        }
        self.token_cache_file.write_text(_json_dumps(payload), encoding="utf-8")

    def _request_bytes(self, request: urllib.request.Request, *, endpoint: str) -> RawResponse:
        guard = _REQUEST_GUARD.get()
        if guard is not None:
            guard()
        timeout = _request_timeout(endpoint, self.timeout)
        if _env_bool("LINGXING_OPENAPI_RATE_LIMIT_ENABLED", True):
            with _RATE_LIMIT_BUCKETS_LOCK:
                bucket = _RATE_LIMIT_BUCKETS.get(_normalize_endpoint(endpoint))
            retry_after = bucket.cooldown() if bucket is not None else 0.0
            if retry_after:
                raise LingxingRequestError("领星接口仍在限流冷却期，未发送请求", endpoint=endpoint,
                                           code="local_rate_limit_timeout", details={"retry_after_seconds": retry_after})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read()
                headers = {str(key): str(value) for key, value in response.info().items()}
                final_url = str(response.geturl() or request.full_url)
        except urllib.error.HTTPError as exc:
            retry_after = _retry_after_seconds(exc.headers.get("Retry-After", "")) if exc.headers else None
            if exc.code == 429 and retry_after is not None and _env_bool("LINGXING_OPENAPI_RATE_LIMIT_ENABLED", True):
                _get_rate_limit_bucket(endpoint, _rate_limit_rule_for_endpoint(endpoint)).defer(retry_after)
            try:
                detail = exc.read().decode("utf-8", errors="ignore")
            except (OSError, HTTPException):
                detail = ""
            raise LingxingTransportError(
                f"HTTP {exc.code}: {detail or '空响应'}",
                endpoint=endpoint,
                code=exc.code,
                hint=hint_for_business_error(exc.code, detail, endpoint),
                details={"retry_after_seconds": retry_after} if retry_after is not None else None,
            ) from exc
        except urllib.error.URLError as exc:
            raise LingxingTransportError(
                f"网络请求失败: {exc}",
                endpoint=endpoint,
                hint=hint_for_business_error(None, str(exc), endpoint),
            ) from exc
        except (OSError, HTTPException) as exc:
            raise LingxingTransportError(
                "读取领星响应超时" if isinstance(exc, TimeoutError) else "读取领星响应失败",
                endpoint=endpoint,
            ) from exc
        _request_timeout(endpoint, self.timeout)
        return RawResponse(body=body, headers=headers, final_url=final_url)

    def _request(
        self, request: urllib.request.Request, *, endpoint: str, parse_float: Callable[[str], Any] | None = None,
    ) -> dict[str, Any]:
        raw_response = self._request_bytes(request, endpoint=endpoint)
        try:
            raw = raw_response.body.decode("utf-8", errors="strict" if parse_float is not None else "ignore")
            return json.loads(raw, parse_float=parse_float)
        except UnicodeDecodeError as exc:
            raise LingxingTransportError("响应不是合法 UTF-8 JSON。", endpoint=endpoint) from exc
        except json.JSONDecodeError as exc:
            if parse_float is not None:
                raise LingxingTransportError("响应不是合法 JSON。", endpoint=endpoint) from exc
            raise LingxingTransportError(
                f"响应不是合法 JSON: {raw[:200]}",
                endpoint=endpoint,
            ) from exc

    def _token_bundle_from_payload(self, payload: dict[str, Any]) -> TokenBundle:
        self._ensure_success(payload, "token")
        data = payload.get("data") or {}
        access_token = str(data.get("access_token") or "")
        refresh_token = str(data.get("refresh_token") or "")
        expires_in = int(data.get("expires_in") or 0)
        if not access_token or not refresh_token or not expires_in:
            raise LingxingRequestError("Token 响应缺少字段", endpoint="token", details={"payload": payload})
        return TokenBundle(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=int(time.time()) + max(expires_in - 120, 60),
        )

    def fetch_access_token(self) -> TokenBundle:
        endpoint = "/api/auth-server/oauth/access-token"
        body, content_type = _multipart_form_data(
            {
                "appId": self.app_id,
                "appSecret": self.app_secret,
            }
        )
        request = urllib.request.Request(
            url=f"{self.base_url}{endpoint}",
            data=body,
            method="POST",
            headers={"Content-Type": content_type},
        )
        self._apply_rate_limit(endpoint)
        payload = self._request(request, endpoint=endpoint)
        bundle = self._token_bundle_from_payload(payload)
        self._write_token_cache(bundle)
        return bundle

    def refresh_access_token(self, refresh_token: str) -> TokenBundle:
        endpoint = "/api/auth-server/oauth/refresh"
        body, content_type = _multipart_form_data(
            {
                "appId": self.app_id,
                "refreshToken": refresh_token,
            }
        )
        request = urllib.request.Request(
            url=f"{self.base_url}{endpoint}",
            data=body,
            method="POST",
            headers={"Content-Type": content_type},
        )
        self._apply_rate_limit(endpoint)
        payload = self._request(request, endpoint=endpoint)
        bundle = self._token_bundle_from_payload(payload)
        self._write_token_cache(bundle)
        return bundle

    def ensure_access_token(self) -> TokenBundle:
        cached = self.get_cached_token()
        if cached and cached.is_valid():
            return cached
        if _CACHE_TOKEN_ONLY.get():
            raise LingxingRequestError("等待网关取得有效的领星令牌", code="ad_scope_token_pending")
        with _TOKEN_REFRESH_LOCK:
            cached = self.get_cached_token()
            if cached and cached.is_valid():
                return cached
            if cached and cached.refresh_token:
                try:
                    refreshed = self.refresh_access_token(cached.refresh_token)
                    if refreshed.is_valid(lead_seconds=0):
                        return refreshed
                except LingxingClientError as exc:
                    if (
                        isinstance(exc, LingxingConfigError)
                        or str(exc.code) in {"429", "local_rate_limit_timeout", "request_budget_exceeded"}
                        or exc.details.get("retry_after_seconds") is not None
                    ):
                        raise
            return self.fetch_access_token()

    def _build_public_query(self, business_params: dict[str, Any]) -> dict[str, str]:
        token_bundle = self.ensure_access_token()
        timestamp = str(int(time.time()))
        params_for_sign = dict(business_params)
        params_for_sign.update(
            {
                "access_token": token_bundle.access_token,
                "app_key": self.app_id,
                "timestamp": timestamp,
            }
        )
        sign = generate_sign(params_for_sign, self.app_id)
        return {
            "access_token": token_bundle.access_token,
            "app_key": self.app_id,
            "timestamp": timestamp,
            "sign": sign,
        }

    def _ensure_success(self, payload: dict[str, Any], endpoint: str) -> None:
        if not isinstance(payload, dict):
            raise LingxingRequestError("领星响应必须为 JSON 对象", endpoint=endpoint)
        code = payload.get("code")
        if code is not None and type(code) not in (str, int):
            raise LingxingRequestError("领星响应状态码格式无效", endpoint=endpoint)
        if code not in SUCCESS_CODES:
            message = payload.get("message") or payload.get("msg") or "未知错误"
            raise LingxingRequestError(
                str(message),
                endpoint=endpoint,
                code=code,
                hint=hint_for_business_error(code, str(message), endpoint),
                details={"payload": payload},
            )

    def _apply_rate_limit(self, endpoint: str) -> None:
        if not _env_bool("LINGXING_OPENAPI_RATE_LIMIT_ENABLED", True):
            return
        endpoint = _normalize_endpoint(endpoint)
        rule = _rate_limit_rule_for_endpoint(endpoint)
        if rule.rate_per_second <= 0:
            return
        timeout = _request_timeout(endpoint, max(0.0, _env_float("LINGXING_OPENAPI_RATE_LIMIT_WAIT_TIMEOUT", 60.0)))
        waited = _get_rate_limit_bucket(endpoint, rule).acquire(timeout)
        if waited is None:
            raise LingxingRequestError(
                "等待领星 OpenAPI 限流令牌超时，请稍后重试或调低客户端并发。",
                endpoint=endpoint,
                code="local_rate_limit_timeout",
                details={
                    "rate_per_second": rule.rate_per_second,
                    "burst": rule.burst,
                    "rule_source": rule.source,
                    "wait_timeout": timeout,
                },
            )

    def get_json(self, path: str, query_params: dict[str, Any] | None = None) -> dict[str, Any]:
        path = f"/{path.lstrip('/')}"
        query_params = dict(query_params or {})
        query_params.pop("access_token", None)
        public_query = self._build_public_query(query_params)
        headers = {"Authorization": f"Bearer {public_query.pop('access_token')}"}
        merged_query = {**public_query, **{key: _stringify_sign_value(value) for key, value in query_params.items()}}
        query = urllib.parse.urlencode(merged_query)
        request = urllib.request.Request(url=f"{self.base_url}{path}?{query}", method="GET", headers=headers)
        self._apply_rate_limit(path)
        payload = self._request(request, endpoint=path)
        self._ensure_success(payload, path)
        return payload

    def post_json(
        self,
        path: str,
        json_body: dict[str, Any] | None = None,
        query_params: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        *,
        parse_float: Callable[[str], Any] | None = None,
    ) -> dict[str, Any]:
        path = f"/{path.lstrip('/')}"
        json_body = dict(json_body or {})
        query_params = dict(query_params or {})
        sign_params = dict(json_body)
        sign_params.update(query_params)
        public_query = self._build_public_query(sign_params)
        access_token = public_query.pop("access_token")
        query = urllib.parse.urlencode(public_query)
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {access_token}"}
        if extra_headers:
            headers.update({str(key): str(value) for key, value in extra_headers.items() if str(key).lower() != "authorization"})
        request = urllib.request.Request(
            url=f"{self.base_url}{path}?{query}",
            data=_json_dumps(json_body).encode("utf-8"),
            method="POST",
            headers=headers,
        )
        self._apply_rate_limit(path)
        payload = (self._request(request, endpoint=path, parse_float=parse_float)
                   if parse_float is not None else self._request(request, endpoint=path))
        self._ensure_success(payload, path)
        return payload

    def paged_post_detailed(
        self,
        path: str,
        body: dict[str, Any],
        *,
        page_size: int,
        data_path: str = "data",
        total_path: str | None = "total",
        next_token_path: str | None = "next_token",
        pagination_mode: str = "offset",
        extra_headers: dict[str, str] | None = None,
        strict_data_list: bool = False,
        strict_offset_max_pages: int | None = None,
    ) -> PagedRows:
        def rows_from(payload: dict[str, Any]) -> list[dict[str, Any]]:
            data = extract_path_value(payload, data_path)
            if not strict_data_list and strict_offset_max_pages is None:
                data = data or []
            if not isinstance(data, list):
                raise LingxingRequestError(
                    f"{path} 返回 {data_path} 不是数组",
                    endpoint=path,
                    details=None if strict_data_list or strict_offset_max_pages is not None else {"payload": payload},
                )
            return data

        results: list[dict[str, Any]] = []
        page_count = 0
        total: int | None = None
        next_token: str | None = None
        if pagination_mode == "next_token":
            seen_tokens: set[str] = set()
            while True:
                page_count += 1
                page_body = dict(body)
                page_body.pop("offset", None)
                page_body.pop("next_token", None)
                page_body["length"] = page_size
                if next_token:
                    page_body["next_token"] = next_token
                payload = self.post_json(path, page_body, extra_headers=extra_headers)
                data = rows_from(payload)
                results.extend(data)
                total_raw = extract_path_value(payload, total_path)
                total = int(total_raw) if total_raw not in (None, "") else total
                new_next_token = extract_path_value(payload, next_token_path)
                if not new_next_token:
                    if total is not None and len(results) < total:
                        raise LingxingRequestError("游标分页提前结束，返回记录数少于 total", endpoint=path)
                    next_token = None
                    break
                next_token = str(new_next_token)
                if next_token in seen_tokens:
                    raise LingxingRequestError("游标分页返回重复 next_token，停止以避免重复或不完整数据", endpoint=path)
                seen_tokens.add(next_token)
            return PagedRows(rows=results, page_count=page_count, total=total, next_token=next_token)

        if pagination_mode == "page":
            page_number = int(body.get("page") or 1)
            while True:
                page_count += 1
                page_body = dict(body)
                page_body["page"] = page_number
                page_body["page_size"] = page_size
                payload = self.post_json(path, page_body, extra_headers=extra_headers)
                data = rows_from(payload)
                results.extend(data)
                total_raw = extract_path_value(payload, total_path)
                total = int(total_raw) if total_raw not in (None, "") else total
                if not data or (total is not None and len(results) >= total) or (total is None and len(data) < page_size):
                    break
                page_number += 1
            return PagedRows(rows=results, page_count=page_count, total=total, next_token=None)

        offset = int(body.get("offset") or 0)
        seen_rows: set[str] = set()
        while True:
            if strict_offset_max_pages is not None and page_count >= strict_offset_max_pages:
                raise LingxingRequestError("授权目录超过分页上限", endpoint=path)
            page_count += 1
            page_body = dict(body)
            page_body["offset"] = offset
            page_body["length"] = page_size
            payload = self.post_json(path, page_body, extra_headers=extra_headers)
            data = rows_from(payload)
            results.extend(data)
            total_raw = extract_path_value(payload, total_path)
            if strict_offset_max_pages is not None:
                value = str(total_raw)
                if not value.isascii() or not value.isdecimal():
                    raise LingxingRequestError("授权目录缺少有效的 total", endpoint=path)
                declared = int(value)
                if total is not None and declared != total:
                    raise LingxingRequestError("授权目录分页期间 total 变化", endpoint=path)
                if (
                    declared > page_size * strict_offset_max_pages or len(data) > page_size
                    or offset + len(data) > declared or (not data and offset < declared)
                ):
                    raise LingxingRequestError("授权目录分页不完整或超过上限", endpoint=path)
                for row in data:
                    fingerprint = json.dumps(row, sort_keys=True, separators=(",", ":"))
                    if fingerprint in seen_rows:
                        raise LingxingRequestError("授权目录分页返回重复记录", endpoint=path)
                    seen_rows.add(fingerprint)
            total = int(total_raw) if total_raw not in (None, "") else total
            offset += len(data)
            if not data or (total is not None and offset >= total) or (total is None and len(data) < page_size):
                break
        return PagedRows(rows=results, page_count=page_count, total=total, next_token=None)

    def paged_post(
        self,
        path: str,
        body: dict[str, Any],
        *,
        page_size: int,
        data_path: str = "data",
        total_path: str | None = "total",
        next_token_path: str | None = "next_token",
        pagination_mode: str = "offset",
        extra_headers: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        return self.paged_post_detailed(
            path,
            body,
            page_size=page_size,
            data_path=data_path,
            total_path=total_path,
            next_token_path=next_token_path,
            pagination_mode=pagination_mode,
            extra_headers=extra_headers,
        ).rows

    def download_file(self, url: str, *, extra_headers: dict[str, str] | None = None) -> DownloadedFile:
        request = urllib.request.Request(url=url, method="GET", headers=extra_headers or {})
        raw_response = self._request_bytes(request, endpoint=url)
        return self._parse_download_response(url, raw_response)

    def _parse_download_response(self, url: str, raw_response: RawResponse) -> DownloadedFile:
        body = raw_response.body
        headers = raw_response.headers
        warnings: list[str] = []
        content_type = headers.get("Content-Type") or headers.get("content-type")
        content_encoding = headers.get("Content-Encoding") or headers.get("content-encoding")
        filename = None
        disposition = headers.get("Content-Disposition") or headers.get("content-disposition") or ""
        if "filename=" in disposition:
            filename = disposition.split("filename=", 1)[1].strip().strip('"')
        parsed_format: str | None = None
        data: Any = None

        lower_url = raw_response.final_url.lower()
        lower_filename = (filename or "").lower()
        is_gzip = content_encoding == "gzip" or lower_url.endswith(".gz") or lower_filename.endswith(".gz")
        if is_gzip:
            body = gzip.decompress(body)
            parsed_format = "gzip"
            if filename and filename.lower().endswith(".gz"):
                filename = filename[:-3]
            if lower_url.endswith(".gz"):
                lower_url = lower_url[:-3]

        is_zip = lower_url.endswith(".zip") or lower_filename.endswith(".zip") or body[:4] == b"PK\x03\x04"
        if is_zip:
            files: list[dict[str, Any]] = []
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                for member in archive.namelist():
                    file_bytes = archive.read(member)
                    parsed_member, member_format = self._parse_table_or_text(member, file_bytes)
                    files.append({"name": member, "format": member_format, "data": parsed_member})
            parsed_format = "zip"
            data = files
        elif content_type and "json" in content_type.lower():
            data = json.loads(body.decode("utf-8", errors="ignore"))
            parsed_format = "json"
        else:
            parse_name = filename or raw_response.final_url
            if str(parse_name).lower().endswith(".gz"):
                parse_name = str(parse_name)[:-3]
            data, member_format = self._parse_table_or_text(str(parse_name), body)
            parsed_format = parsed_format or member_format
            if member_format is None:
                warnings.append("未识别下载文件格式，按文本返回。")

        return DownloadedFile(
            url=url,
            final_url=raw_response.final_url,
            filename=filename,
            content_type=content_type,
            content_encoding=content_encoding,
            size=len(raw_response.body),
            parsed_format=parsed_format,
            data=data,
            warnings=warnings,
        )

    def _parse_table_or_text(self, name: str, body: bytes) -> tuple[Any, str | None]:
        lower_name = (name or "").lower()
        text = body.decode("utf-8", errors="ignore")
        if lower_name.endswith(".json"):
            return json.loads(text), "json"
        if lower_name.endswith(".csv"):
            return list(csv.DictReader(io.StringIO(text))), "csv"
        if lower_name.endswith(".tsv") or ("\t" in text and "\n" in text):
            return list(csv.DictReader(io.StringIO(text), delimiter="\t")), "tsv"
        return text, "text"
