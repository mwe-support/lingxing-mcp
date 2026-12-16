"""Finance settlement summaries scoped to current ERP multiplatform store grants."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from .client import check_openapi_request_budget, openapi_request_budget
from .erp_scope import _catalog_rows, _id, _name, _rows, _store_names
from .errors import LingxingConfigError, LingxingRequestError

TOOL_NAME = "lingxing_multiplatform_settlement_profit"
PROFIT_ENDPOINT = "/basicOpen/finance/settlement/profitList"
CATALOG_ENDPOINT = "/pb/mp/shop/v2/getSellerList"
PLATFORMS = {"tiktok": "10011", "shopify": "10002", "walmart": "10008"}
ORDER_DETAIL_PLATFORMS = {**PLATFORMS, "ebay": "10003", "aliexpress": "10005"}
CATALOG_INTERVAL = 600
ACCOUNT_MAX_AGE = 600
CATALOG_MAX_AGE = 900
_MAX_PIN_BYTES = 128 * 1024
_STORE_ID = re.compile(r"[1-9][0-9]{0,29}")
_AMOUNT = re.compile(r"[+-]?[0-9]{1,30}(?:\.[0-9]{1,20})?")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_LOG = logging.getLogger(__name__)
StoreKey = tuple[str, str]

SCHEMA = {
    "type": "object",
    "properties": {
        "platform": {"type": "string", "enum": list(PLATFORMS), "description": "多平台名称。"},
        "store_id": {"type": "string", "pattern": _STORE_ID.pattern, "description": "已授权的多平台店铺 ID，必须传字符串；不是亚马逊 SID。"},
        "start_date": {"type": "string", "format": "date", "description": "按结算日期筛选，含起始日。"},
        "end_date": {"type": "string", "format": "date", "description": "按结算日期筛选，含结束日；最多 31 个自然日。"},
    },
    "required": ["platform", "store_id", "start_date", "end_date"],
    "additionalProperties": False,
}


def _store_id(value: Any) -> str:
    value = str(value) if type(value) is int else value
    if not isinstance(value, str) or not _STORE_ID.fullmatch(value):
        raise ValueError("Invalid platform store identifier")
    return value


def _bounded_file(path: Path) -> bytes:
    with path.open("rb") as stream:
        value = stream.read(_MAX_PIN_BYTES + 1)
    if len(value) > _MAX_PIN_BYTES:
        raise ValueError("Shop identity file exceeds size limit")
    return value


def catalog_total(value: Any) -> int:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,4}", value):
        value = int(value)
    if type(value) is not int or not 0 <= value <= 2000:
        raise ValueError("Invalid platform shop total")
    return value


def tenant_key(app_id: str) -> str:
    return hashlib.sha256(app_id.encode("utf-8")).hexdigest()


class FinanceSettlementScope:
    def __init__(self, client: Any, pins_file: Path, *, clock=time.monotonic) -> None:
        self.client = client
        self.pins_file = pins_file
        self.tenant_key = tenant_key(client.app_id)
        self.clock = clock
        self.lock = threading.Lock()
        self.accounts: tuple[float, dict[int, set[str]]] | None = None
        self.directory: tuple[float, dict[StoreKey, str]] | None = None

    def invalidate_accounts(self) -> None:
        with self.lock:
            self.accounts = None

    def capture_accounts(self, payload: dict[str, Any], started: float) -> None:
        try:
            rows = _catalog_rows(payload)
            counts = Counter(_id(row.get("uid")) for row in rows)
            by_uid = {
                uid: _store_names(row.get("seller"))
                for row in rows
                if counts[(uid := _id(row.get("uid")))] == 1
                and type(row.get("status")) in (str, int) and str(row["status"]) == "1"
            }
            with self.lock:
                if self.accounts is None or started > self.accounts[0]:
                    self.accounts = (started, by_uid)
        except (KeyError, TypeError, ValueError):
            self.invalidate_accounts()
            _LOG.warning("finance_settlement_accounts_unavailable")

    def _fetch_directory(self) -> dict[StoreKey, str]:
        rows: list[dict[str, Any]] = []
        total: int | None = None
        limit = 200
        for offset in range(0, 2000, limit):
            payload = self.client.post_json(CATALOG_ENDPOINT, {"offset": offset, "length": limit})
            data = payload["data"]
            page_total = catalog_total(data["total"])
            if total is not None and total != page_total:
                raise ValueError("Platform shop total changed during refresh")
            total = page_total
            page = _rows(data["list"])
            if len(page) != min(limit, total - offset):
                raise ValueError("Incomplete platform shop page")
            rows.extend(page)
            if len(rows) == total:
                break
        if len(rows) != total:
            raise ValueError("Incomplete platform shop directory")
        items: dict[StoreKey, tuple[str, bool]] = {}
        counts: Counter[str] = Counter()
        ambiguous: set[str] = set()
        for row in rows:
            platform = str(_id(row["platform_code"]))
            # Other platforms participate in name uniqueness, even when their IDs use another format.
            key = (platform, _store_id(row["store_id"]) if platform in ORDER_DETAIL_PLATFORMS.values() else str(row["store_id"]))
            label = _name(row["store_name"])
            if not label or key in items:
                raise ValueError("Invalid or duplicate platform shop")
            status = row.get("status")
            sync = row.get("is_sync")
            usable = type(status) in (int, str) and str(status) == "1" and type(sync) in (int, str) and str(sync) == "1"
            counts[label] += 1
            parts = _store_names(label)
            if parts != {label}:
                ambiguous.update(parts)
                ambiguous.add(label)
            items[key] = (label, usable)
        return {
            key: label for key, (label, usable) in items.items()
            if usable and counts[label] == 1 and label not in ambiguous and key[0] in ORDER_DETAIL_PLATFORMS.values()
        }

    def refresh_directory(self, *, raise_on_failure: bool = False) -> bool:
        started = self.clock()
        try:
            with openapi_request_budget(60, cached_token_only=True):
                directory = self._fetch_directory()
                with self.lock:
                    check_openapi_request_budget(CATALOG_ENDPOINT)
                    if self.directory is None or started > self.directory[0]:
                        self.directory = (started, directory)
        except Exception as exc:
            with self.lock:
                self.directory = None
            _LOG.warning("finance_settlement_directory_unavailable type=%s", type(exc).__name__)
            if raise_on_failure:
                raise
            return False
        return True

    def _read_pins(self) -> dict[StoreKey, str]:
        manifest = json.loads(_bounded_file(self.pins_file))
        if manifest["tenant_key"] != self.tenant_key or manifest["version"] != 1:
            raise ValueError("Unverified settlement directory identity")
        pins: dict[StoreKey, str] = {}
        names: set[str] = set()
        for entry in _rows(manifest["stores"]):
            platform = str(entry["platform_code"])
            if platform not in ORDER_DETAIL_PLATFORMS.values():
                raise ValueError("Unexpected settlement platform")
            key = (platform, _store_id(entry["store_id"]))
            label = _name(entry["store_name"])
            if not label or key in pins or label in names:
                raise ValueError("Invalid or duplicate settlement identity")
            pins[key] = label
            names.add(label)
        return pins

    def allowed(self, uid: int) -> set[StoreKey]:
        with self.lock:
            accounts, directory = self.accounts, self.directory
            now = self.clock()
            if (
                accounts is None or directory is None
                or now - accounts[0] >= ACCOUNT_MAX_AGE or now - directory[0] >= CATALOG_MAX_AGE
                or uid not in accounts[1]
            ):
                return set()
            try:
                pins = self._read_pins()
            except (AttributeError, KeyError, OSError, OverflowError, RecursionError, TypeError, ValueError):
                return set()
            return {
                key for key, label in pins.items()
                if directory[1].get(key) == label and label in accounts[1][uid]
            }


def request_scope(
    arguments: dict[str, Any], *, platforms: Mapping[str, str] = PLATFORMS,
) -> tuple[StoreKey, dict[str, Any]]:
    try:
        if not isinstance(arguments, dict) or set(arguments) != set(SCHEMA["required"]):
            raise ValueError("Invalid request fields")
        platform = platforms[arguments["platform"]]
        if not isinstance(arguments["store_id"], str):
            raise ValueError("Expected string identifier")
        store = _store_id(arguments["store_id"])
        values = (arguments["start_date"], arguments["end_date"])
        if not all(isinstance(value, str) and _DATE.fullmatch(value) for value in values):
            raise ValueError("Expected YYYY-MM-DD")
        start, end = map(date.fromisoformat, values)
        if not 0 <= (end - start).days < 31:
            raise ValueError("Invalid date range")
    except (KeyError, TypeError, ValueError):
        raise LingxingConfigError("结算利润查询参数无效。", code="finance_settlement_invalid") from None
    return (platform, store), {
        "summaryField": "2", "queryMode": 1, "pageNum": 1, "pageSize": 20, "dateRangeType": 0,
        "platformCodes": [platform], "sids": [store], "startDate": values[0], "endDate": values[1],
    }


def _amount(value: Any, *, percentage: bool = False) -> str | None:
    if value is None:
        return None
    if percentage:
        if not isinstance(value, str) or not value.endswith("%"):
            raise ValueError("Unverified percentage unit")
        value = value[:-1]
    elif type(value) in (int, Decimal):
        value = format(value, "f") if type(value) is Decimal and -50 < value.adjusted() < 50 else str(value)
    if not isinstance(value, str) or not _AMOUNT.fullmatch(value):
        raise ValueError("Invalid financial decimal")
    return value


def query_summary(client: Any, key: StoreKey, body: dict[str, Any]) -> dict[str, Any]:
    payload = client.post_json(PROFIT_ENDPOINT, body, parse_float=Decimal)
    try:
        data = payload["data"]
        rows = _rows(data["dataList"])
        count = data.get("totalCount")
        # Lingxing omits the count on some empty first pages, including Walmart.
        if (rows or count is not None) and (type(count) is not int or count != len(rows) or count > 1):
            raise ValueError("Incomplete or mixed summary")
        result = []
        for row in rows:
            actual = (str(_id(row["platformCode"])), _store_id(row["storeId"]))
            if actual != key:
                raise ValueError("Unverified store identity")
            currency = row["currency"]
            if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
                raise ValueError("Invalid currency")
            items = row["profitItems"]
            if not isinstance(items, dict):
                raise ValueError("Invalid profit items")
            result.append({
                "platform_code": key[0], "store_id": key[1], "currency": currency,
                "sales_amount": _amount(items.get("salesAmount")),
                "settlement_amount": _amount(items.get("platformSettlement")),
                "profit": _amount(items.get("profit")),
                "profit_margin_percent": _amount(items.get("profitMargin"), percentage=True),
            })
    except (ArithmeticError, KeyError, TypeError, ValueError):
        raise LingxingRequestError("结算利润响应范围或格式无法确认。", code="finance_settlement_unverified") from None
    return {"ok": True, "data": {"items": result}, "meta": {"dimension": "store", "date_basis": "settlement"}, "warnings": []}
