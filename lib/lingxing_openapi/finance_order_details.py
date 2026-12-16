"""Scoped, bounded order settlement reads and asynchronous Excel exports."""

from __future__ import annotations

import base64
import hmac
import json
import queue
import re
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from .auth import AuthMatch
from .client import check_openapi_request_budget, openapi_request_budget, openapi_request_guard
from .errors import LingxingConfigError, LingxingRequestError, scoped_erp_error_view
from .finance_settlement import ORDER_DETAIL_PLATFORMS, PROFIT_ENDPOINT, StoreKey, _amount, _id, _store_id, request_scope
from .xlsx_export import write_records_xlsx
from .xlsx_profiles import MULTIPLATFORM_ORDER_METRICS

TOOL_NAME = "lingxing_multiplatform_settlement_profit_order_details"
DOWNLOAD_PATH = "/mcp"
DOWNLOAD_HEADER = "X-Mcp-Export-Job"
EXPORT_PROFILE = "multiplatform_settlement_order_details"
MAX_ROWS = 20_000
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_SPOOL_BYTES = 100 * 1024 * 1024
MAX_JOBS = 32
MAX_SCOPE_STORES = 100
STORES_PER_BATCH = 20
JOB_TTL = 86_400
JOB_BUDGET = 900
CURSOR_TTL = 900
_PLATFORM_NAMES = {v: k for k, v in ORDER_DETAIL_PLATFORMS.items()}
_JOB_ID = re.compile(r"[a-f0-9]{32}")
_PUBLIC_TEXT = {
    "platform_order_no": "platformOrderNo", "order_item_no": "orderItemNo", "transaction_type": "transactionType",
    "local_sku": "localSku", "msku": "msku", "msku_id": "mskuId", "product_name": "productName", "cost_source": "costSource",
    "platform_name": "platformName", "store_name": "storeName",
}
_QUERY_FIELDS = {
    "platform_code", "store_id", "platform_order_no", "order_item_no", "transaction_type", "settlement_date", "currency",
    "sales_amount", "settlement_amount", "profit", "profit_margin_percent",
}

SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["query", "export", "status"], "description": "读取一页、提交 Excel 导出或查进度。"},
        "platform": {"type": "string", "enum": list(ORDER_DETAIL_PLATFORMS), "description": "读取时使用的单一平台。"},
        "store_id": {"type": "string", "description": "读取时指定获授权的多平台店铺 ID；不是 Amazon SID。"},
        "start_date": {"type": "string", "format": "date", "description": "结算开始日。"},
        "end_date": {"type": "string", "format": "date", "description": "结算结束日，含首尾最多 31 天。"},
        "page_size": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20, "description": "读取一页的记录数。"},
        "cursor": {"type": "string", "description": "网关返回的续页游标，不与筛选项混用。"},
        "scope": {"type": "string", "enum": ["stores", "all_authorized"], "description": "导出指定店铺或当前全部获授权店铺。"},
        "stores": {
            "type": "array", "items": {
                "type": "object", "properties": {"platform": {"type": "string", "enum": list(ORDER_DETAIL_PLATFORMS)}, "store_id": {"type": "string"}},
                "required": ["platform", "store_id"], "additionalProperties": False,
            }, "minItems": 1, "maxItems": MAX_SCOPE_STORES, "description": "导出的已授权平台和店铺列表。",
        },
        "job_id": {"type": "string", "description": "由当前成员提交的导出作业号。"},
    },
    "required": ["action"],
    "additionalProperties": False,
}


def denied() -> LingxingConfigError:
    return LingxingConfigError("订单结算利润访问受限。", code="finance_settlement_denied")


def invalid() -> LingxingConfigError:
    return LingxingConfigError("订单明细参数无效。", code="finance_settlement_invalid")


def incomplete() -> LingxingRequestError:
    return LingxingRequestError("结算订单明细不完整或归属无法核实。", code="finance_orders_incomplete")


def _txt(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if type(value) not in (str, int) or len(str(value)) > 300:
        raise ValueError("Invalid report text")
    return str(value)


def _page(client: Any, stores: tuple[StoreKey, ...], start: str, end: str, page: int, size: int) -> tuple[int, list[dict[str, Any]]]:
    platform = stores[0][0]
    body = {
        "summaryField": "1", "queryMode": 2, "dateRangeType": 0, "pageNum": page, "pageSize": size,
        "platformCodes": [platform], "sids": [store for _, store in stores], "startDate": start, "endDate": end,
    }
    response = client.post_json(PROFIT_ENDPOINT, body, parse_float=Decimal)
    try:
        data = response["data"]
        rows, expected = data["dataList"], data.get("totalCount")
        if not isinstance(rows, list):
            raise ValueError("Invalid page")
        if page == 1 and not rows and expected is None:
            expected = 0
        if type(expected) is not int or expected < 0 or len(rows) != min(size, max(0, expected - (page - 1) * size)):
            raise ValueError("Incomplete page")
        accepted = set(stores)
        seen = set()
        normalized = []
        for row in rows:
            key = (str(_id(row["platformCode"])), _store_id(row["storeId"]))
            uid = _txt(row.get("uniqueId"))
            transaction_date = row["settlementTime"][:10]
            currency = row["currency"]
            identity = (*key, uid)
            if (
                key not in accepted or not uid or identity in seen or not start <= date.fromisoformat(transaction_date).isoformat() <= end
                or not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency)
            ):
                raise ValueError("Invalid row ownership or identity")
            seen.add(identity)
            profit = row["profitItems"]
            if not isinstance(profit, dict):
                raise ValueError("Invalid profit items")
            normalized.append({
                "platform_code": key[0], "store_id": key[1], "settlement_date": transaction_date, "currency": currency,
                "_row_id": uid, **{k: _txt(row.get(v)) for k, v in _PUBLIC_TEXT.items()},
                **{k: _amount(profit.get(v), percentage=k == "profit_margin_percent")
                   for _, k, v in MULTIPLATFORM_ORDER_METRICS},
            })
        return expected, normalized
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        raise incomplete() from None


@dataclass
class ExportJob:
    job_id: str
    owner: AuthMatch
    stores: tuple[StoreKey, ...]
    start: str
    end: str
    expires: float
    status: str = "queued"
    rows: int = 0
    reason: str | None = None


class FinanceOrderDetails:
    def __init__(self, client: Any, allowed: Callable[[AuthMatch], set[StoreKey]], spool: Path) -> None:
        self.client, self.allowed = client, allowed
        self.temp = tempfile.TemporaryDirectory(prefix="orders-", dir=spool)
        self.spool = Path(self.temp.name)
        self.key = secrets.token_bytes(32)
        self.jobs: dict[str, ExportJob] = {}
        self.queue: queue.Queue[str | None] = queue.Queue(MAX_JOBS)
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.worker = threading.Thread(target=self._run, name="lingxing-finance-orders", daemon=True)
        self.worker.start()

    def close(self) -> None:
        self.closed.set()
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            pass
        self.worker.join(3)
        if not self.worker.is_alive():
            self.temp.cleanup()

    def _check(self, member: AuthMatch, stores: tuple[StoreKey, ...]) -> None:
        if self.closed.is_set() or not stores or not set(stores).issubset(self.allowed(member)):
            raise denied()

    @staticmethod
    def _owner(member: AuthMatch) -> tuple[str, int | None]:
        return member.token_id, member.lingxing_uid

    def _sign_cursor(self, member: AuthMatch, filters: dict[str, Any], page: int, total: int, previous: tuple[str, ...]) -> str:
        value = [self._owner(member), filters, page, total, previous, int(time.time()) + CURSOR_TTL]
        body = base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode())
        return body.decode() + "." + hmac.digest(self.key, body, "sha256").hex()

    def _read_cursor(self, cursor: Any, member: AuthMatch) -> tuple[dict[str, Any], int, int, tuple[str, ...]]:
        try:
            if not isinstance(cursor, str) or len(cursor) > 24_000 or not cursor.isascii():
                raise ValueError("Invalid cursor")
            body, signature = cursor.split(".")
            if not hmac.compare_digest(hmac.digest(self.key, body.encode(), "sha256").hex(), signature):
                raise ValueError("Invalid cursor signature")
            owner, filters, page, total, previous, expiry = json.loads(base64.urlsafe_b64decode(body))
            if tuple(owner) != self._owner(member) or expiry <= int(time.time()):
                raise ValueError("Expired or unauthorized cursor")
            return filters, page, total, tuple(previous)
        except (KeyError, TypeError, ValueError):
            raise invalid() from None

    @staticmethod
    def _filters(arguments: dict[str, Any]) -> tuple[StoreKey, str, str]:
        key, body = request_scope(
            {k: arguments.get(k) for k in ("platform", "store_id", "start_date", "end_date")},
            platforms=ORDER_DETAIL_PLATFORMS,
        )
        return key, body["startDate"], body["endDate"]

    def query(self, member: AuthMatch, arguments: dict[str, Any]) -> dict[str, Any]:
        if set(arguments) == {"action", "cursor"}:
            filters, page, prior_total, previous = self._read_cursor(arguments["cursor"], member)
        else:
            if set(arguments) - {"action", "platform", "store_id", "start_date", "end_date", "page_size"}:
                raise invalid()
            filters = {k: v for k, v in arguments.items() if k != "action"}
            page, prior_total, previous = 1, None, ()
        key, start, end = self._filters(filters)
        size = filters.get("page_size", 20)
        if type(size) is not int or not 1 <= size <= 50:
            raise invalid()
        check = lambda: self._check(member, (key,))
        check()
        with openapi_request_budget(30, cached_token_only=True), openapi_request_guard(check):
            try:
                total, rows = _page(self.client, (key,), start, end, page, size)
            finally:
                check()
        identifiers = tuple(hmac.digest(self.key, row["_row_id"].encode(), "sha256").hex() for row in rows)
        if prior_total is not None and (prior_total != total or set(previous).intersection(identifiers)):
            raise incomplete()
        cursor = self._sign_cursor(member, filters, page + 1, total, identifiers) if page * size < total else None
        return {"items": [{k: v for k, v in row.items() if k in _QUERY_FIELDS} for row in rows],
                "page": page, "returned_count": len(rows), "next_cursor": cursor}

    def submit(self, member: AuthMatch, arguments: dict[str, Any]) -> dict[str, Any]:
        if set(arguments) - {"action", "start_date", "end_date", "scope", "stores"}:
            raise invalid()
        _, start, end = self._filters({**arguments, "platform": "tiktok", "store_id": "1"})
        if arguments.get("scope") == "all_authorized" and "stores" not in arguments:
            stores = tuple(sorted(self.allowed(member)))
        elif arguments.get("scope") == "stores":
            source = arguments.get("stores")
            if not isinstance(source, list) or not 1 <= len(source) <= MAX_SCOPE_STORES:
                raise invalid()
            try:
                stores = tuple(sorted({
                    (ORDER_DETAIL_PLATFORMS[r["platform"]], _store_id(r["store_id"])) for r in source
                    if isinstance(r, dict) and set(r) == {"platform", "store_id"} and isinstance(r["store_id"], str)
                }))
                if len(stores) != len(source):
                    raise ValueError("Invalid or duplicate store")
            except (KeyError, TypeError, ValueError):
                raise invalid() from None
        else:
            raise invalid()
        if len(stores) > MAX_SCOPE_STORES:
            raise invalid()
        self._check(member, stores)
        with self.lock:
            for job in self.jobs.values():
                if self._owner(job.owner) == self._owner(member) and job.status in {"queued", "running"}:
                    if (job.stores, job.start, job.end) == (stores, start, end):
                        return {"job_id": job.job_id, "status": job.status}
                    raise LingxingRequestError("已有导出正在执行。", code="finance_orders_busy")
            if len(self.jobs) >= MAX_JOBS:
                raise LingxingRequestError("导出队列或文件配额已满。", code="finance_orders_busy")
            job = ExportJob(secrets.token_hex(16), member, stores, start, end, time.time() + JOB_TTL)
            self.jobs[job.job_id] = job
            self.queue.put_nowait(job.job_id)
        return {"job_id": job.job_id, "status": job.status}

    @staticmethod
    def _batches(stores: tuple[StoreKey, ...]):
        for platform in sorted({p for p, _ in stores}):
            selected = tuple(key for key in stores if key[0] == platform)
            for start in range(0, len(selected), STORES_PER_BATCH):
                yield selected[start:start + STORES_PER_BATCH]

    def _access(self, member: AuthMatch, job_id: Any) -> ExportJob:
        if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
            raise denied()
        with self.lock:
            job = self.jobs.get(job_id)
        if job is None or self._owner(job.owner) != self._owner(member) or job.expires <= time.time():
            raise denied()
        self._check(member, job.stores)
        return job

    def status(self, member: AuthMatch, arguments: dict[str, Any]) -> dict[str, Any]:
        if set(arguments) != {"action", "job_id"}:
            raise invalid()
        job = self._access(member, arguments["job_id"])
        with self.lock:
            result = {"job_id": job.job_id, "status": job.status, "row_count": job.rows,
                      "platforms": sorted({_PLATFORM_NAMES[platform] for platform, _ in job.stores})}
            if job.status == "ready":
                result.update({"download_path": DOWNLOAD_PATH, "download_job_header": DOWNLOAD_HEADER,
                               "expires_at_unix": int(job.expires)})
            elif job.reason:
                result["reason"] = job.reason
        self._check(member, job.stores)
        return result

    def download(self, member: AuthMatch, job_id: str) -> Path:
        job = self._access(member, job_id)
        if job.status != "ready":
            raise denied()
        return self.spool / f"{job.job_id}.xlsx"

    def _purge(self) -> None:
        with self.lock:
            for job_id, job in list(self.jobs.items()):
                if job.expires <= time.time():
                    self.jobs.pop(job_id)
                    (self.spool / f"{job_id}.xlsx").unlink(missing_ok=True)
                elif job.status == "ready" and not set(job.stores).issubset(self.allowed(job.owner)):
                    job.status, job.reason, job.rows = "failed", "scope_unavailable", 0
                    (self.spool / f"{job_id}.xlsx").unlink(missing_ok=True)

    def _run(self) -> None:
        while not self.closed.is_set():
            self._purge()
            try:
                job_id = self.queue.get(timeout=15)
            except queue.Empty:
                continue
            if job_id is None or self.closed.is_set():
                break
            with self.lock:
                job = self.jobs.get(job_id)
                if job:
                    job.status = "running"
            if job:
                self._export(job)

    def _export(self, job: ExportJob) -> None:
        output = self.spool / f"{job.job_id}.xlsx"
        temp = self.spool / f"{job.job_id}.partial"
        def check() -> None:
            self._check(job.owner, job.stores)
            if job.expires <= time.time():
                raise denied()
            check_openapi_request_budget(PROFIT_ENDPOINT)
        try:
            records: list[dict[str, Any]] = []
            seen: set[tuple[str, str, str]] = set()
            with scoped_erp_error_view(), openapi_request_budget(JOB_BUDGET, cached_token_only=True), openapi_request_guard(check):
                for stores in self._batches(job.stores):
                    size, page = 200, 1
                    check()
                    total, rows = _page(self.client, stores, job.start, job.end, page, size)
                    first_page = rows
                    if total + len(records) > MAX_ROWS:
                        raise LingxingRequestError("导出行数超过限制。", code="finance_orders_limit")
                    while True:
                        check()
                        for row in rows:
                            identity = (row["platform_code"], row["store_id"], row["_row_id"])
                            if identity in seen:
                                raise incomplete()
                            seen.add(identity)
                        records.extend(rows)
                        with self.lock:
                            job.rows = len(records)
                        if page * size >= total:
                            break
                        page += 1
                        count, rows = _page(self.client, stores, job.start, job.end, page, size)
                        if count != total:
                            raise incomplete()
                    if page > 1:
                        if _page(self.client, stores, job.start, job.end, 1, size) != (total, first_page):
                            raise incomplete()
                        if _page(self.client, stores, job.start, job.end, page, size) != (total, rows):
                            raise incomplete()
                check()
                write_records_xlsx(records, temp, profile=EXPORT_PROFILE)
                size_bytes = temp.stat().st_size
                if size_bytes > MAX_FILE_BYTES or size_bytes + sum(
                    file.stat().st_size for file in self.spool.glob("*.xlsx")
                ) > MAX_SPOOL_BYTES:
                    raise LingxingRequestError("导出文件超过大小限制。", code="finance_orders_limit")
                check()
                temp.replace(output)
                check()
                with self.lock:
                    job.status, job.expires = "ready", time.time() + JOB_TTL
        except Exception as exc:
            output.unlink(missing_ok=True)
            code = getattr(exc, "code", None)
            safe = {"finance_settlement_denied", "finance_orders_incomplete", "finance_orders_limit"}
            with self.lock:
                job.status, job.rows, job.reason = "failed", 0, code if code in safe else "export_failed"
        finally:
            temp.unlink(missing_ok=True)

    def call(self, member: AuthMatch, arguments: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(arguments, dict) or not self.allowed(member):
            raise denied()
        action = arguments.get("action")
        if action == "query":
            data = self.query(member, arguments)
        elif action == "export":
            data = self.submit(member, arguments)
        elif action == "status":
            data = self.status(member, arguments)
        else:
            raise invalid()
        return {"ok": True, "data": data, "meta": {"date_basis": "settlement"}, "warnings": []}
