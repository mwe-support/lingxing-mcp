"""Read-only Amazon FBM order management with scoped detail references."""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable

from .auth import AuthMatch
from .client import openapi_request_budget, openapi_request_guard
from .errors import LingxingConfigError, LingxingRequestError, scoped_erp_error_view
from .report_access import MAX_REFERENCE_LENGTH, ReportAccess

TOOL_NAME = "lingxing_amazon_fbm_orders"
LIST_ENDPOINT = "/erp/sc/routing/order/Order/getOrderList"
DETAIL_ENDPOINT = "/erp/sc/routing/order/Order/getOrderDetail"
STORE_ENDPOINT = "/pb/mp/shop/v2/getSellerList"
DELIVERY_ENDPOINT = "/pb/mp/order/v2/list"
MAX_RECONCILIATION_PAGES = 10
DELIVERY_PAGE_SIZE = 100  # The ERP index rejects some valid MCP lengths (e.g. 2 and 10).
REFERENCE_TTL = 15 * 60
MAX_SHOP_REQUESTS_PER_CALL = 5
MAX_PAGES_PER_SHOP = 1000
_REFERENCE_KIND = "amazon_fbm_order"
_PAGE_KIND = "amazon_fbm_page_v2"
_ALL_PAGE_KIND = "amazon_fbm_all_page_v2"
_ORDER_NUMBER = re.compile(r"[1-9][0-9]{0,39}")
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_BEIJING_TIME = timezone(timedelta(hours=8))
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?: [0-9]{2}:[0-9]{2}:[0-9]{2})?")
_STATUSES = {2, 3, 4, 5, 6}
_LIST_FIELDS = (
    "order_number", "status", "order_from", "country_code", "purchase_time", "payment_time", "wid",
    "warehouse_name", "logistics_type_name", "logistics_provider_name",
)
_DETAIL_FIELDS = (
    "order_number", "order_status", "order_from_name", "purchase_time", "payment_time", "platform", "shop_name",
    "wid", "warehouse_name", "tracking_number", "logistics_type_name", "logistics_provider_name",
    "logistics_freight", "logistics_freight_currency_code",
)
_ITEM_FIELDS = ("platform_order_id", "order_item_no", "MSKU", "sku", "product_name", "quality")
_ITEM_ID_FIELDS = ("platform_order_id", "order_item_no", "MSKU", "sku")

SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["list", "detail"], "description": "读取单店或全部已授权店铺的订单列表，或按订单引用查详情。"},
        "sid": {"type": "integer", "minimum": 1, "description": "列表可省略以逐店查询全部已授权店铺；详情必须传列表行里的 SID。"},
        "time_type": {"type": "string", "enum": ["purchase_time", "delivery_time"], "default": "purchase_time",
                      "description": "列表按订购时间（默认）或 ERP 实际发货时间筛选。发货模式仅查已发货，不是亚马逊标发时间。"},
        "start_time": {"type": "string", "description": "列表起点（含），YYYY-MM-DD 或 YYYY-MM-DD HH:mm:ss。两个时间都省略时默认北京时间当天。"},
        "end_time": {"type": "string", "description": "列表终点（含）。传时间时起止须一起传，订购跨度最多 31 天，发货最多 30 个完整自然日。"},
        "statuses": {"type": "array", "items": {"type": "integer", "enum": sorted(_STATUSES)},
                     "description": "2 已发货、3 未付款、4 待审核、5 待发货、6 已取消。"},
        "cursor": {"type": "string", "description": "列表续页游标；单店维持原 SID，全店不传 SID。"},
        "length": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
        "order_ref": {"type": "string", "description": "列表返回的 15 分钟有效订单引用；不是系统单号。"},
    },
    "required": ["action"],
    "additionalProperties": False,
}


def invalid() -> LingxingConfigError:
    return LingxingConfigError("亚马逊自发货订单参数或引用无效。", code="fbm_order_invalid")


def denied() -> LingxingConfigError:
    return LingxingConfigError("当前成员无权使用亚马逊自发货订单工具。", code="fbm_order_denied")


def _unverified() -> LingxingRequestError:
    return LingxingRequestError("无法验证亚马逊自发货订单的店铺归属或响应格式。", code="fbm_order_unverified")


def _page_changed() -> LingxingRequestError:
    return LingxingRequestError("上游分页已变化，请缩短时间范围并从首页重查。", code="fbm_order_page_changed")


def _order_number(value: Any) -> str:
    if type(value) not in (int, str) or not _ORDER_NUMBER.fullmatch(str(value)):
        raise ValueError("Invalid ERP order number")
    return str(value)


def _scalar(value: Any) -> str | int | None:
    if value is None:
        return None
    if type(value) is int:
        return value
    if type(value) in (str, Decimal) and len(str(value)) <= 512:
        return str(value)
    raise ValueError("Invalid response field")


def _project(row: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {name: _scalar(row[name]) for name in fields if name in row}


def _project_item(row: dict[str, Any]) -> dict[str, Any]:
    item = _project(row, _ITEM_FIELDS)
    for name in _ITEM_ID_FIELDS:
        if item.get(name) is not None:
            item[name] = str(item[name])
    return item


def _time(value: Any, *, end: bool = False) -> datetime:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        raise ValueError("Invalid time")
    if len(value) == 10:
        value += " 23:59:59" if end else " 00:00:00"
    return datetime.strptime(value, _TIME_FORMAT)


def _list_filters(args: dict[str, Any], now: float) -> dict[str, Any]:
    try:
        if set(args) - {"action", "sid", "time_type", "start_time", "end_time", "statuses", "length"}:
            raise ValueError("Unknown list filter")
        mode = args.get("time_type", "purchase_time")
        if mode not in ("purchase_time", "delivery_time"):
            raise ValueError("Invalid time type")
        if "start_time" not in args and "end_time" not in args:
            today = datetime.fromtimestamp(now, _BEIJING_TIME).date().isoformat()
            start, end = _time(today), _time(today, end=True)
        else:
            start, end = _time(args.get("start_time")), _time(args.get("end_time"), end=True)
        if not timedelta(0) <= end - start <= timedelta(days=31):
            raise ValueError("Invalid time window")
        length = args.get("length", 20)
        if type(length) is not int or not 1 <= length <= 100:
            raise ValueError("Invalid pagination")
        statuses = args.get("statuses", [])
        if not isinstance(statuses, list) or len(statuses) > len(_STATUSES) or any(type(s) is not int or s not in _STATUSES for s in statuses):
            raise ValueError("Invalid status")
        if mode == "delivery_time":
            # Both exclusive upstream bounds must still fit inside 31 days.
            if set(statuses) - {2} or end - start > timedelta(days=31, seconds=-2):
                raise ValueError("Invalid delivery filters")
            statuses = [2]
    except (TypeError, ValueError):
        raise invalid() from None
    body = {"length": length,
            "start_time": start.strftime(_TIME_FORMAT), "end_time": end.strftime(_TIME_FORMAT)}
    if statuses:
        body["order_status"] = ",".join(map(str, sorted(set(statuses))))
    if mode == "delivery_time":
        body["time_type"] = mode
    return body


def _shop_fingerprint(sids: list[int], scope: dict[int, str]) -> str:
    try:
        raw = json.dumps([(sid, scope[sid]) for sid in sids], separators=(",", ":"))
    except KeyError:
        raise LingxingConfigError("亚马逊店铺授权范围已收窄，请重新查询。", code="erp_scope_changed") from None
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def _scope_limit() -> LingxingConfigError:
    return LingxingConfigError("查询范围超出续页限制，请指定店铺或缩短日期。", code="fbm_order_scope_limit")


def _checked_page(rows: Any, total: Any, offset: int, length: int) -> tuple[list[dict[str, Any]], int]:
    if isinstance(total, str) and re.fullmatch(r"[0-9]{1,12}", total):
        total = int(total)
    if (type(total) is not int or total < 0 or not isinstance(rows, list)
            or len(rows) != min(length, max(0, total - offset)) or not all(isinstance(r, dict) for r in rows)):
        raise _unverified()
    return rows, total


def _erp_time(value: Any) -> str:
    if type(value) not in (str, int) or not re.fullmatch(r"[1-9][0-9]{0,9}", str(value)):
        raise ValueError("Invalid ERP timestamp")
    return datetime.fromtimestamp(int(value), _BEIJING_TIME).strftime(_TIME_FORMAT)


def _verify_row(row: Any, sid: int, shop: str, *, detail: bool = False) -> None:
    if not isinstance(row, dict):
        raise ValueError("Invalid order row")
    for key in ("sid", "seller_sid"):
        if key in row and (type(row[key]) not in (str, int) or str(row[key]) != str(sid)):
            raise ValueError("Order store differs")
    if (detail or "shop_name" in row) and (
        not isinstance(row.get("shop_name"), str) or row["shop_name"].strip().casefold() != shop
    ):
        raise ValueError("Order store name differs")
    if (detail or "platform" in row) and (
        not isinstance(row.get("platform"), str) or row["platform"].strip().casefold() != "amazon"
    ):
        raise ValueError("Not an Amazon order")


class AmazonFbmOrders:
    def __init__(self, client: Any, access: ReportAccess, *, clock: Callable[[], float] = time.time):
        self.client, self.access, self.clock = client, access, clock

    def _wrap_cursor(self, state: list[Any], kind: str, member: AuthMatch, sid: int) -> str:
        cursor = self.access.wrap_value(json.dumps(state, separators=(",", ":")), kind, member, sid)
        if len(cursor) > MAX_REFERENCE_LENGTH:
            raise _scope_limit()
        return cursor

    def _list_state(
        self, member: AuthMatch, sid: int, shop: str, args: dict[str, Any],
    ) -> tuple[dict[str, Any], int | None, set[str]]:
        if "cursor" not in args:
            return {**_list_filters(args, self.clock()), "sid": str(sid), "page": 1}, None, set()
        try:
            if set(args) != {"action", "sid", "cursor"}:
                raise ValueError("Cursor must be used alone")
            body, pinned_shop, total, history, expires = json.loads(
                self.access.unwrap(args["cursor"], _PAGE_KIND, member, sid),
            )
            if pinned_shop != shop or type(expires) is not int or expires <= self.clock():
                raise ValueError("Expired or changed store")
            return body, total, set(history)
        except (LingxingConfigError, TypeError, ValueError):
            raise invalid() from None

    def _amazon_directory(self) -> dict[int, tuple[str, str]]:
        # Identity lookup only. The directory never grants a member access to a store.
        stores: dict[int, tuple[str, str]] = {}
        ids: set[str] = set()
        expected = None
        try:
            for offset in range(0, 2000, 200):
                data = self.client.post_json(STORE_ENDPOINT, {
                    "platform_code": [10001], "offset": offset, "length": 200,
                })["data"]
                rows, total = _checked_page(data["list"], data["total"], offset, 200)
                if expected is not None and expected != total:
                    raise _unverified()
                expected = total
                for row in rows:
                    sid, store = int(_order_number(row["sid"])), _order_number(row["store_id"])
                    name = row["store_name"].strip().casefold()
                    if str(row["platform_code"]) != "10001" or not name or sid in stores or store in ids:
                        raise _unverified()
                    stores[sid] = (name, store)
                    ids.add(store)
                if len(stores) == total:
                    return stores
        except (KeyError, TypeError, ValueError, AttributeError):
            raise _unverified() from None
        raise _scope_limit()

    def _delivery_page(self, sid: int, shop: str, body: dict[str, Any],
                       directory: dict[int, tuple[str, str]]) -> tuple[list[dict[str, Any]], int, dict[str, str]]:
        identity = directory.get(sid)
        if not identity or identity[0] != shop or body.get("pinned_store", identity[1]) != identity[1]:
            raise _unverified()
        body["pinned_store"] = identity[1]
        length = body["length"]
        offset = (body["page"] - 1) * length
        # Lingxing can shuffle the same result between calls. Only advance by
        # full upstream batches; slice a canonical order within each batch.
        block_start = offset - offset % DELIVERY_PAGE_SIZE
        selected: dict[str, str] = {}
        deliveries: dict[str, str] = {}
        pinned = body.pop("block_digest", None)
        total = None
        while block_start < offset + length:
            block, count = self._delivery_batch(sid, shop, body, block_start)
            if total is not None and total != count:
                raise _page_changed()
            total = count
            digest = hashlib.sha256(json.dumps(block, separators=(",", ":")).encode("ascii")).hexdigest()
            if block_start < offset and pinned != digest:
                raise _page_changed()
            for position, (number, delivered, purchased) in enumerate(block, block_start):
                if number in deliveries:
                    raise _page_changed()
                deliveries[number] = delivered
                if offset <= position < offset + length:
                    selected[number] = purchased
            block_start += DELIVERY_PAGE_SIZE
            if offset + length < min(block_start, total):
                body["block_digest"] = digest
            if block_start >= total:
                break
        if total is None or len(selected) != min(length, max(0, total - offset)):
            raise _unverified()
        return self._resolve_purchases(sid, shop, selected), total, deliveries

    def _delivery_batch(self, sid: int, shop: str, body: dict[str, Any],
                        offset: int) -> tuple[list[tuple[str, str, str]], int]:
        start, end = body["start_time"], body["end_time"]
        data = self.client.post_json(DELIVERY_ENDPOINT, {
            "platform_code": [10001], "store_id": [body["pinned_store"]], "order_status": 6, "include_delete": False,
            "date_type": "global_delivery_time", "offset": offset, "length": DELIVERY_PAGE_SIZE,
            "start_time": int(_time(start).replace(tzinfo=_BEIJING_TIME).timestamp()) - 1,
            "end_time": int(_time(end).replace(tzinfo=_BEIJING_TIME).timestamp()) + 1,
        })["data"]
        candidates, total = _checked_page(data["list"], data["total"], offset, DELIVERY_PAGE_SIZE)
        seen: set[str] = set()
        block = []
        # total/has_more describe the whole result, not just the MCP slice.
        for row in candidates:
            _verify_row(row, sid, shop)
            number = _order_number(row["global_order_no"])
            delivered = _erp_time(row["global_delivery_time"])
            if (str(row["store_id"]) != body["pinned_store"] or row.get("store_name", shop).strip().casefold() != shop
                    or str(row.get("platform_code", 10001)) != "10001"
                    or str(row["status"]) != "6" or str(row["delivery_type"]) != "2"
                    or not start <= delivered <= end or number in seen):
                raise _unverified()
            seen.add(number)
            block.append((number, delivered, _erp_time(row["global_purchase_time"])))
        block.sort(key=lambda item: (item[1], int(item[0])))
        return block, total

    def _resolve_purchases(self, sid: int, shop: str, purchases: dict[str, str]) -> list[dict[str, Any]]:
        # Resolve only the index hits against the native FBM list. Never use the
        # shipment window as a purchase filter: orders may have been placed much earlier.
        resolved: dict[str, dict[str, Any]] = {}
        requests = 0
        groups: list[list[str]] = []
        for number in sorted(purchases, key=purchases.__getitem__):
            if not groups or _time(purchases[number]) - _time(purchases[groups[-1][0]]) >= timedelta(days=31):
                groups.append([])
            groups[-1].append(number)
        while groups:
            targets = groups.pop(0)
            first, last = purchases[targets[0]], purchases[targets[-1]]
            group = set(targets)
            page, expected = 1, None
            while group:
                if requests >= MAX_RECONCILIATION_PAGES:
                    raise LingxingConfigError("原生 FBM 核对已达请求上限，未返回部分结果。可减小每页条数；单笔仍超限请在 ERP 核对。",
                                              code="fbm_reconciliation_limit")
                requests += 1
                payload = self.client.post_json(LIST_ENDPOINT, {
                    "sid": str(sid), "order_status": "2", "start_time": first,
                    "end_time": last, "page": page, "length": 100,
                }, parse_float=Decimal)
                rows, count = _checked_page(payload["data"], payload["total"], (page - 1) * 100, 100)
                if expected is not None and expected != count:
                    raise _unverified()
                expected = count
                for row in rows:
                    _verify_row(row, sid, shop)
                    number = _order_number(row["order_number"])
                    if number not in targets:
                        continue
                    if (number not in group or row["status"] != "已发货"
                            or row["purchase_time"] != purchases[number]):
                        raise _unverified()
                    resolved[number] = row
                    group.remove(number)
                if group and page * 100 >= count:
                    raise _unverified()
                # If a broad scan cannot finish in budget, bisect outstanding
                # purchase timestamps. A single timestamp is already minimal.
                if group and first != last and count - page * 100 > (MAX_RECONCILIATION_PAGES - requests) * 100:
                    pending = [n for n in targets if n in group]
                    times = sorted({purchases[n] for n in pending})
                    pivot = times[len(times) // 2]
                    groups[:0] = [part for part in ([n for n in pending if purchases[n] < pivot],
                                                    [n for n in pending if purchases[n] >= pivot]) if part]
                    break
                page += 1
        return [resolved[n] for n in purchases]

    def _fetch_page(
        self, member: AuthMatch, sid: int, shop: str, body: dict[str, Any],
        expected_total: int | None, history: set[str], directory: dict[int, tuple[str, str]] | None = None,
    ) -> tuple[dict[str, Any], list[str]]:
        try:
            page, length = body["page"], body["length"]
            deliveries = {}
            if body.get("time_type") == "delivery_time":
                rows, total, deliveries = self._delivery_page(
                    sid, shop, body, directory if directory is not None else self._amazon_directory(),
                )
            else:
                payload = self.client.post_json(LIST_ENDPOINT, body, parse_float=Decimal)
                rows, total = _checked_page(payload["data"], payload["total"], (page - 1) * length, length)
            formatted, seen, fingerprints = [], set(), set()
            expires = int(self.clock()) + REFERENCE_TTL
            for row in rows:
                _verify_row(row, sid, shop)
                number = _order_number(row["order_number"])
                if number in seen:
                    raise ValueError("Duplicate order")
                seen.add(number)
                fingerprints.add(hashlib.sha256(number.encode("ascii")).hexdigest()[:32])
                numbers = row.get("platform_list", [])
                if not isinstance(numbers, list) or len(numbers) > 100:
                    raise ValueError("Invalid platform order references")
                data = _project(row, _LIST_FIELDS)
                if number in deliveries:
                    data["delivery_time"] = deliveries[number]
                data["order_number"] = number
                data.update({"sid": sid, "shop_name": shop})
                data["platform_order_ids"] = [str(v) for v in numbers if _scalar(v) not in (None, "")]
                data["order_ref"] = self.access.wrap_value(json.dumps([number, shop, expires]), _REFERENCE_KIND, member, sid)
                formatted.append(data)
        except (AttributeError, KeyError, TypeError, ValueError):
            raise _unverified() from None
        if expected_total is not None and (total != expected_total or history & fingerprints):
            raise _page_changed()
        has_more = page * length < total
        return {"items": formatted, "total": total, "page": page, "length": length, "has_more": has_more}, sorted(history | fingerprints)

    def _list(self, member: AuthMatch, sid: int, shop: str, args: dict[str, Any]) -> dict[str, Any]:
        body, expected_total, history = self._list_state(member, sid, shop, args)
        data, seen = self._fetch_page(member, sid, shop, body, expected_total, history)
        data.update({"start_time": body["start_time"], "end_time": body["end_time"],
                     "time_type": body.get("time_type", "purchase_time")})
        data["next_cursor"] = None
        if data["has_more"]:
            if body["page"] >= MAX_PAGES_PER_SHOP:
                raise _scope_limit()
            state = [{**body, "page": body["page"] + 1}, shop, data["total"], seen, int(self.clock()) + REFERENCE_TTL]
            data["next_cursor"] = self._wrap_cursor(state, _PAGE_KIND, member, sid)
        return data

    def _list_all(
        self, member: AuthMatch, args: dict[str, Any], get_scope: Callable[[], dict[int, str]],
    ) -> dict[str, Any]:
        shops = get_scope()
        if not shops:
            raise denied()
        if "cursor" in args:
            try:
                if set(args) != {"action", "cursor"}:
                    raise ValueError("Cursor cannot change filters")
                sids, fingerprint, filters, index, done_total, pending, expires = json.loads(
                    self.access.unwrap(args["cursor"], _ALL_PAGE_KIND, member, 0),
                )
                if type(expires) is not int or expires <= self.clock():
                    raise ValueError("Expired cursor")
            except (LingxingConfigError, TypeError, ValueError):
                raise invalid() from None
        else:
            filters = _list_filters(args, self.clock())
            sids = sorted(shops)
            fingerprint = _shop_fingerprint(sids, shops)
            index, done_total, pending = 0, 0, None

        def recheck() -> None:
            if _shop_fingerprint(sids, get_scope()) != fingerprint:
                raise LingxingConfigError("亚马逊店铺身份已变化，请重新查询。", code="erp_scope_changed")

        items: list[dict[str, Any]] = []
        recheck()
        with scoped_erp_error_view(), openapi_request_budget(30, cached_token_only=True), openapi_request_guard(recheck):
            try:
                directory = self._amazon_directory() if filters.get("time_type") == "delivery_time" else None
                if directory is not None:
                    if any(sid not in directory or directory[sid][0] != shops[sid] for sid in sids):
                        raise _unverified()
                    mapping = _shop_fingerprint(sids, {sid: directory[sid][1] for sid in sids})
                    if "cursor" in args and filters.get("directory_fingerprint") != mapping:
                        raise LingxingConfigError("亚马逊店铺身份已变化，请重新查询。", code="erp_scope_changed")
                    filters["directory_fingerprint"] = mapping
                for _ in range(MAX_SHOP_REQUESTS_PER_CALL):
                    if index >= len(sids):
                        break
                    sid = sids[index]
                    page, expected_total, history = pending[:3] if pending is not None else (1, None, [])
                    body = {**filters, "sid": str(sid), "page": page}
                    if pending and len(pending) == 4:
                        body["block_digest"] = pending[3]
                    data, seen = self._fetch_page(member, sid, shops[sid], body, expected_total, set(history), directory)
                    items = data["items"]
                    if data["has_more"]:
                        if page >= MAX_PAGES_PER_SHOP:
                            raise _scope_limit()
                        pending = [page + 1, data["total"], seen]
                        if "block_digest" in body:
                            pending.append(body["block_digest"])
                    else:
                        done_total += data["total"]
                        index += 1
                        pending = None
                    # A caller receives no more than one nonempty store page per response.
                    if items or pending:
                        break
            finally:
                recheck()
        has_more = index < len(sids)
        cursor = None
        if has_more:
            state = [sids, fingerprint, filters, index, done_total, pending, int(self.clock()) + REFERENCE_TTL]
            cursor = self._wrap_cursor(state, _ALL_PAGE_KIND, member, 0)
        return {"items": items, "scope": "all_authorized", "total": None if has_more else done_total,
                "store_count": len(sids), "completed_store_count": index, "length": filters["length"],
                "start_time": filters["start_time"], "end_time": filters["end_time"],
                "time_type": filters.get("time_type", "purchase_time"),
                "has_more": has_more, "next_cursor": cursor}

    def _detail(
        self, member: AuthMatch, sid: int, shop: str, args: dict[str, Any], recheck_scope: Callable[[], None],
    ) -> dict[str, Any]:
        try:
            if set(args) != {"action", "sid", "order_ref"}:
                raise ValueError("Invalid detail filters")
            number, pinned_shop, expires = json.loads(self.access.unwrap(args["order_ref"], _REFERENCE_KIND, member, sid))
            if pinned_shop != shop or type(expires) is not int or expires <= self.clock():
                raise ValueError("Expired or changed store")
            number = _order_number(number)
        except (LingxingConfigError, TypeError, ValueError):
            raise invalid() from None
        def recheck_reference() -> None:
            recheck_scope()
            if expires <= self.clock():
                raise invalid()

        recheck_reference()
        with openapi_request_guard(recheck_reference):
            try:
                payload = self.client.post_json(DETAIL_ENDPOINT, {"order_number": number}, parse_float=Decimal)
            finally:
                recheck_reference()
        try:
            row = payload["data"]
            _verify_row(row, sid, shop, detail=True)
            if _order_number(row["order_number"]) != number:
                raise ValueError("Order number differs")
            items = row["order_item"]
            if not isinstance(items, list) or len(items) > 500 or any(not isinstance(item, dict) for item in items):
                raise ValueError("Invalid order items")
            data = _project(row, _DETAIL_FIELDS)
            data["order_number"] = number
            data["items"] = [_project_item(item) for item in items]
            return data
        except (AttributeError, KeyError, TypeError, ValueError):
            raise _unverified() from None

    def call(self, member: AuthMatch, args: dict[str, Any], get_scope: Callable[[], dict[int, str]]) -> dict[str, Any]:
        if not isinstance(args, dict):
            raise invalid()
        action = args.get("action")
        if action not in ("list", "detail"):
            raise invalid()
        if action == "list" and "sid" not in args:
            data = self._list_all(member, args, get_scope)
            return {"ok": True, "data": data, "meta": {"scope": "all_authorized", "action": action}, "warnings": []}
        sid = args.get("sid")
        if type(sid) is not int or sid <= 0:
            raise invalid()

        def check_shop(sid: int) -> str:
            shop_name = get_scope().get(sid)
            if shop_name is None:
                raise LingxingConfigError("无法确认当前成员的亚马逊店铺权限", code="erp_scope_changed")
            return shop_name

        shop = check_shop(sid)
        def recheck() -> None:
            if check_shop(sid) != shop:
                raise denied()
        with scoped_erp_error_view(), openapi_request_budget(30, cached_token_only=True), openapi_request_guard(recheck):
            try:
                data = self._list(member, sid, shop, args) if action == "list" else self._detail(member, sid, shop, args, recheck)
            finally:
                recheck()
        return {"ok": True, "data": data, "meta": {"sid": sid, "action": action}, "warnings": []}
