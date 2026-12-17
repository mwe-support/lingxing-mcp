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
        "start_time": {"type": "string", "description": "列表订购时间起点，YYYY-MM-DD 或 YYYY-MM-DD HH:mm:ss。两个时间都省略时默认北京时间当天。"},
        "end_time": {"type": "string", "description": "列表订购时间终点。传时间时起止须一起传，跨度不超过 31 天。"},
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
        if set(args) - {"action", "sid", "start_time", "end_time", "statuses", "length"}:
            raise ValueError("Unknown list filter")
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
    except (TypeError, ValueError):
        raise invalid() from None
    body = {"length": length,
            "start_time": start.strftime(_TIME_FORMAT), "end_time": end.strftime(_TIME_FORMAT)}
    if statuses:
        body["order_status"] = ",".join(map(str, sorted(set(statuses))))
    return body


def _shop_fingerprint(sids: list[int], scope: dict[int, str]) -> str:
    try:
        raw = json.dumps([(sid, scope[sid]) for sid in sids], separators=(",", ":"))
    except KeyError:
        raise LingxingConfigError("亚马逊店铺授权范围已收窄，请重新查询。", code="erp_scope_changed") from None
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def _scope_limit() -> LingxingConfigError:
    return LingxingConfigError("查询范围超出续页限制，请指定店铺或缩短日期。", code="fbm_order_scope_limit")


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

    def _fetch_page(
        self, member: AuthMatch, sid: int, shop: str, body: dict[str, Any],
        expected_total: int | None, history: set[str],
    ) -> tuple[dict[str, Any], list[str]]:
        payload = self.client.post_json(LIST_ENDPOINT, body, parse_float=Decimal)
        try:
            rows, total = payload["data"], payload["total"]
            if isinstance(total, str) and re.fullmatch(r"[0-9]{1,12}", total):
                total = int(total)
            page, length = body["page"], body["length"]
            if type(total) is not int or total < 0 or not isinstance(rows, list) or len(rows) != min(length, max(0, total - (page - 1) * length)):
                raise ValueError("Incomplete page")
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
                data["order_number"] = number
                data.update({"sid": sid, "shop_name": shop})
                data["platform_order_ids"] = [str(v) for v in numbers if _scalar(v) not in (None, "")]
                data["order_ref"] = self.access.wrap_value(json.dumps([number, shop, expires]), _REFERENCE_KIND, member, sid)
                formatted.append(data)
        except (AttributeError, KeyError, TypeError, ValueError):
            raise _unverified() from None
        if expected_total is not None and (total != expected_total or history & fingerprints):
            raise LingxingRequestError("上游分页已变化，请缩短时间范围并从首页重查。", code="fbm_order_page_changed")
        has_more = page * length < total
        return {"items": formatted, "total": total, "page": page, "length": length, "has_more": has_more}, sorted(history | fingerprints)

    def _list(self, member: AuthMatch, sid: int, shop: str, args: dict[str, Any]) -> dict[str, Any]:
        body, expected_total, history = self._list_state(member, sid, shop, args)
        data, seen = self._fetch_page(member, sid, shop, body, expected_total, history)
        data.update({"start_time": body["start_time"], "end_time": body["end_time"]})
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
                for _ in range(MAX_SHOP_REQUESTS_PER_CALL):
                    if index >= len(sids):
                        break
                    sid = sids[index]
                    page, expected_total, history = pending if pending is not None else (1, None, [])
                    body = {**filters, "sid": str(sid), "page": page}
                    data, seen = self._fetch_page(member, sid, shops[sid], body, expected_total, set(history))
                    items = data["items"]
                    if data["has_more"]:
                        if page >= MAX_PAGES_PER_SHOP:
                            raise _scope_limit()
                        pending = [page + 1, data["total"], seen]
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
