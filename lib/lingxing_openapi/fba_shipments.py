"""Read FBA shipments and their optional detail sections."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import date
from math import isfinite
from typing import Any

from .client import LingxingOpenAPIClient
from .errors import LingxingClientError, LingxingConfigError, LingxingRequestError


LIST = "/erp/sc/data/fba_report/shipmentList"
STA_DETAIL = "/amzStaServer/openapi/inbound-shipment/shipmentDetailList"
STA_BOXES = "/amzStaServer/openapi/inbound-shipment/listShipmentBoxes"
BOXES = "/erp/sc/routing/fba/shipment/boxInfo"
RECEIPTS = "/erp/sc/data/fba_report/receivedInventory"
FBA_SHIPMENT_ENDPOINTS = (LIST, STA_DETAIL, STA_BOXES, BOXES, RECEIPTS)
SECTIONS = ("items", "logistics", "sta_detail", "boxes", "receipts")
DETAIL_SECTIONS = {"sta_detail", "boxes", "receipts"}
STATUSES = (
    "UNCONFIRMED", "IN_TRANSIT", "DELIVERED", "CHECKED_IN", "ABANDONED",
    "DELETED", "CLOSED", "CANCELLED", "WORKING", "RECEIVING", "SHIPPED", "READY_TO_SHIP",
)
# shortcut: bound inline detail rather than adding a separate file export.
DETAIL_PREVIEW = 50
ITEM_FIELDS = "asin fnsku msku sku quantity_shipped quantity_received quantity_shipped_local init_quantity_shipped"


def _select(row: dict, names: str) -> dict:
    selected = {}
    for key in names.split():
        if key not in row:
            continue
        value = row[key]
        if value is None or type(value) in (str, int, bool) or (type(value) is float and isfinite(value)):
            selected[key] = value
    return selected


def _error_code(error: LingxingClientError) -> int | str | None:
    code = error.code
    if type(code) is int or (isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", code)):
        return code
    return None


def _rows(value: Any) -> list[dict]:
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise LingxingRequestError("领星 FBA 接口返回的列表结构无效")
    return value


def _preview(rows: list[dict], fields: str) -> dict:
    return {"count": len(rows), "truncated": len(rows) > DETAIL_PREVIEW,
            "rows": [_select(row, fields) for row in rows[:DETAIL_PREVIEW]]}


def _window(args: dict, start_key: str, end_key: str) -> tuple[str, str]:
    start, end = args.get(start_key), args.get(end_key)
    if (not isinstance(start, str) or not isinstance(end, str)
            or not all(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) for value in (start, end))):
        raise LingxingConfigError(f"{start_key} 和 {end_key} 必须成对填写 YYYY-MM-DD")
    try:
        if date.fromisoformat(start) < date.fromisoformat(end):
            return start, end
    except ValueError:
        pass
    raise LingxingConfigError(f"{start_key} 和 {end_key} 必须是有效日期，且开始早于结束")


def _text_array(args: dict, key: str) -> list[str]:
    values = args.get(key, [])
    if not isinstance(values, list) or any(not isinstance(value, str) or not value for value in values):
        raise LingxingConfigError(f"{key} 必须是非空字符串组成的数组")
    return list(dict.fromkeys(values))


def _sid(value: Any) -> int:
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value):
        return int(value)
    raise LingxingRequestError("无法验证 FBA 货件的店铺 SID")


def _units(value: Any) -> int | None:
    if type(value) not in (str, int) or not re.fullmatch(r"-?[0-9]{1,19}", str(value)):
        return None
    return int(value)


def _sum_units(rows: list[dict], key: str) -> int | None:
    if not rows:
        return None
    total = 0
    for row in rows:
        units = _units(row.get(key))
        if units is None:
            return None
        total += units
    return total


def _difference(declared: int | None, received: int | None) -> int | None:
    return declared - received if declared is not None and received is not None else None


def _item_preview(rows: list[dict]) -> dict:
    preview = _preview(rows, ITEM_FIELDS)
    for row in preview["rows"]:
        row["quantity_difference"] = _difference(
            _units(row.get("quantity_shipped")), _units(row.get("quantity_received")),
        )
    return preview


def _text(value: Any) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


def _address_summary(value: Any) -> dict | None:
    if not isinstance(value, dict):
        return None
    address = {}
    for key in ("country_code", "state_or_province_code", "city", "postal_code"):
        field = _text(value.get(key))
        if field is not None:
            address[key] = field
    return address or None


def _parcel_tracking(list_row: dict, sta_row: dict | None, sta_unavailable: bool) -> dict:
    valid_source = False
    invalid = sta_unavailable
    boxes: set[str] = set()
    packages: dict[tuple[str, str], dict] = {}
    sources = [list_row.get("tracking_number_list")]
    if sta_row is not None:
        sources.append(sta_row.get("trackingNumberList"))
    for raw in sources:
        if not isinstance(raw, list):
            invalid = True
            continue
        valid_source = True
        for row in raw:
            if not isinstance(row, dict):
                invalid = True
                continue
            box_id = _text(row.get("box_id")) or _text(row.get("boxId"))
            if not box_id:
                invalid = True
                continue
            boxes.add(box_id)
            for key in ("tracking_number", "trackingNumber", "tractracking_numberkingNumber"):
                value = row.get(key)
                if value is not None and not isinstance(value, str):
                    invalid = True
                tracking_number = _text(value)
                if tracking_number:
                    packages[box_id, tracking_number] = {"box_id": box_id, "tracking_number": tracking_number}
    if not valid_source or (invalid and not packages):
        return {"status": "unavailable", "packages": None}
    tracked_boxes = Counter(box_id for box_id, _ in packages)
    missing = len(boxes - tracked_boxes.keys())
    conflicts = sum(count > 1 for count in tracked_boxes.values())
    if not packages:
        status = "no_data"
    else:
        status = "partial" if invalid or missing or conflicts else "available"
    return {
        "status": status,
        "packages": _preview(list(packages.values()), "box_id tracking_number"),
        "missing_box_count": missing,
        "conflicting_box_count": conflicts,
    }


def _logistics(list_row: dict, sta_row: dict | None, sta_status: str) -> dict:
    sta = sta_row or {}
    mode = _text(sta.get("shippingMode")) or _text(list_row.get("shipping_mode"))
    if mode == "GROUND_SMALL_PARCEL":
        tracking = {"kind": "small_parcel", **_parcel_tracking(list_row, sta_row, sta_row is None and sta_status == "unavailable")}
    elif mode in {"FREIGHT_LTL", "FREIGHT_FTL"}:
        bill_of_lading = _text(list_row.get("bill_of_lading_number"))
        pro_number = _text(list_row.get("freight_bill_number"))
        pickup_id = _text(sta.get("pickUpId"))
        tracking = {
            "kind": "freight",
            "status": "available" if any((bill_of_lading, pro_number, pickup_id)) else "no_data",
            "bill_of_lading_number": bill_of_lading,
            "pro_number": pro_number,
            "pickup_id": pickup_id,
            "pickup_status": ("available" if pickup_id else "no_data") if sta_row is not None else sta_status,
        }
    else:
        tracking = {"kind": "unknown", "status": "unverified_type"}
    return {
        "amazon_reference_id": _text(sta.get("amazonReferenceId")) or _text(list_row.get("reference_id")),
        "carrier_method_name": _text(list_row.get("alpha_name")),
        "carrier_method_code": _text(sta.get("alphaCode")) or _text(list_row.get("alpha_code")),
        "shipping_mode": mode,
        "shipping_solution": _text(sta.get("shippingSolution")) or _text(list_row.get("shipping_solution")),
        "ship_from": _address_summary(list_row.get("ship_from_address")),
        "ship_to": _address_summary(list_row.get("ship_to_address")),
        "tracking": tracking,
    }


def _sta_row(client: LingxingOpenAPIClient, path: str, shipment: dict) -> dict:
    data = client.post_json(path, {
        "sid": shipment["sid"], "shipmentConfirmationId": shipment["shipment_id"],
    }).get("data")
    rows = _rows(data.get("shipmentList") if isinstance(data, dict) else None)
    if path == STA_DETAIL:
        matches = [row for row in rows if row.get("shipmentConfirmationId") == shipment["shipment_id"]
                   and _sid(row.get("sid")) == shipment["sid"]]
    else:
        matches = [row for row in rows if row.get("shipmentId") == shipment["sta_shipment_id"]]
    if len(matches) != 1:
        raise LingxingRequestError("无法唯一关联 STA 明细和已验证的货件")
    return matches[0]


def _boxes(client: LingxingOpenAPIClient, shipment: dict) -> dict:
    if shipment["is_sta"] == "1":
        if not shipment["sta_shipment_id"]:
            raise LingxingRequestError("货件列表未提供 STA 内部货件 ID")
        data = _sta_row(client, STA_BOXES, shipment)
        boxes = _rows(data.get("shipmentPackingList"))
        pallets = _rows(data.get("palletList"))
        result = _preview(boxes, "boxId localBoxId box_name length width height lengthUnit weight weightUnit")
        result["pallets"] = _preview(pallets, "length width height lengthUnit weight weightUnit quantity stackability")
        contents_key, fields = "productList", "asin fnsku msku sku quantityInBox"
    elif shipment["is_sta"] == "0":
        data = client.post_json(BOXES, {"sid": shipment["sid"], "shipment_id": shipment["shipment_id"]}).get("data")
        boxes = _rows(data.get("box_list") if isinstance(data, dict) else None)
        result = _preview(boxes, "box_length box_width box_height box_dimensions_unit box_weight box_weight_unit box_num")
        result.update(_select(data, "box_type"))
        contents_key, fields = "box_mskus", "fulfillment_network_sku msku quantity_in_case"
    else:
        raise LingxingRequestError("货件列表未提供明确的 STA 类型")
    for source, box in zip(boxes, result["rows"]):
        contents = source.get(contents_key)
        if shipment["is_sta"] == "0" and contents is None:
            box["items"] = None
        else:
            box["items"] = _preview(_rows(contents), fields)
    return result


def query_fba_shipments(client: LingxingOpenAPIClient, args: dict[str, Any]) -> dict:
    sids = args.get("sids")
    if not isinstance(sids, list) or not sids or any(type(sid) is not int or sid <= 0 for sid in sids):
        raise LingxingConfigError("sids 必须是非空的正整数数组")
    scope = set(sids)
    start, end = _window(args, "start_date", "end_date")
    ids = _text_array(args, "shipment_ids")
    statuses = _text_array(args, "shipment_statuses")
    include = set(_text_array(args, "include"))
    if len(ids) > 50 or any(not re.fullmatch(r"[A-Za-z0-9-]{1,100}", value) for value in ids):
        raise LingxingConfigError("shipment_ids 最多 50 个有效货件单号")
    if set(statuses) - set(STATUSES) or include - set(SECTIONS):
        raise LingxingConfigError("shipment_statuses 或 include 含有未知值")
    if include & DETAIL_SECTIONS and not 1 <= len(ids) <= 10:
        raise LingxingConfigError("展开 STA、装箱或到货流水时必须指定 1 到 10 个货件单号")
    offset, limit = args.get("offset", 0), args.get("limit", 50)
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise LingxingConfigError("offset 必须为非负整数，limit 必须为 1 到 100 的整数")
    body = {"sid": ",".join(map(str, sorted(scope))), "start_date": start, "end_date": end,
            "offset": offset, "length": limit}
    if ids:
        body["shipment_id"] = ",".join(ids)
    if statuses:
        body["shipment_status"] = ",".join(statuses)
    if "updated_start_date" in args or "updated_end_date" in args:
        updated_start, updated_end = _window(args, "updated_start_date", "updated_end_date")
        body.update(extra_date_field="update", start_extra_date=updated_start, end_extra_date=updated_end)
    try:
        payload = client.post_json(LIST, body)
    except LingxingClientError as error:
        raise LingxingRequestError("查询 FBA 货件列表失败", endpoint=LIST, code=_error_code(error)) from error
    data = payload.get("data")
    upstream_rows = _rows(data.get("list") if isinstance(data, dict) else None)
    total = payload.get("total")
    if total is not None and not re.fullmatch(r"[0-9]{1,19}", str(total)):
        raise LingxingRequestError("FBA 货件列表返回了无效的总条数", endpoint=LIST)
    total = int(total) if total is not None else None
    warnings: list[dict] = []

    def warn(shipment: dict, section: str, status: str, error: LingxingClientError | None = None) -> None:
        shipment[section] = None
        notice = {"sid": shipment["sid"], "shipment_id": shipment["shipment_id"], "section": section, "status": status}
        code = _error_code(error) if error is not None else None
        if code is not None:
            notice["code"] = code
        warnings.append(notice)

    shipments = []
    matched_rows = []
    seen = set()
    requested_ids = set(ids)
    skipped_awd = 0
    for row in upstream_rows:
        sid, shipment_id = _sid(row.get("sid")), row.get("shipment_id")
        if (sid not in scope or not isinstance(shipment_id, str)
                or not re.fullmatch(r"[A-Za-z0-9-]{1,100}", shipment_id)
                or (ids and shipment_id not in requested_ids)):
            raise LingxingRequestError("FBA 货件列表返回了无法验证归属的货件", endpoint=LIST)
        if str(row.get("is_awd")) == "1":
            skipped_awd += 1
            continue
        if (sid, shipment_id) in seen:
            raise LingxingRequestError("FBA 货件列表返回了重复货件", endpoint=LIST)
        seen.add((sid, shipment_id))
        shipment = _select(row, "seller shipment_name shipment_status destination_fulfillment_center_id "
                           "gmt_create gmt_modified shipped_time receiving_time closed_time sta_inbound_plan_id")
        sta_type = row.get("is_sta")
        sta_id = row.get("sta_shipment_id")
        shipment.update(sid=sid, shipment_id=shipment_id,
                        is_sta=str(sta_type) if type(sta_type) in (int, str) and str(sta_type) in ("0", "1") else None,
                        sta_shipment_id=sta_id if isinstance(sta_id, str) else None,
                        item_count=None, quantity_declared=None, quantity_received=None, quantity_difference=None)
        try:
            items = _rows(row.get("item_list"))
        except LingxingRequestError as error:
            warn(shipment, "items", "unavailable", error)
        else:
            declared, received = _sum_units(items, "quantity_shipped"), _sum_units(items, "quantity_received")
            shipment.update(item_count=len(items), quantity_declared=declared, quantity_received=received,
                            quantity_difference=_difference(declared, received))
            if "items" in include:
                shipment["items"] = _item_preview(items)
        shipments.append(shipment)
        matched_rows.append(row)
    next_offset = offset + len(upstream_rows)
    has_more = bool(upstream_rows) and (next_offset < total if total is not None else len(upstream_rows) >= limit)
    if not upstream_rows and total is not None and offset < total:
        raise LingxingRequestError("FBA 货件列表分页提前结束", endpoint=LIST)
    if include & DETAIL_SECTIONS and (len(shipments) > 10 or has_more or offset):
        raise LingxingConfigError("货件明细需要在单页确认全部匹配项；请缩小货件单号或店铺范围，并从 offset=0 开始")

    receipt_stores = defaultdict(list)
    id_counts = Counter(row["shipment_id"] for row in upstream_rows)
    for shipment, list_row in zip(shipments, matched_rows):
        sta_row = None
        sta_status = "not_applicable" if shipment["is_sta"] == "0" else "not_queried"
        if "sta_detail" in include:
            if shipment["is_sta"] != "1":
                warn(shipment, "sta_detail", "not_applicable" if shipment["is_sta"] == "0" else "unverified_type")
                if shipment["is_sta"] is None:
                    sta_status = "unavailable"
            else:
                try:
                    sta_row = _sta_row(client, STA_DETAIL, shipment)
                    shipment["sta_detail"] = _select(sta_row, "alphaCode startDate endDate shipingTime shippingMode shippingSolution warehouseId")
                    shipment["sta_detail"]["items"] = _preview(_rows(sta_row.get("itemList")), "asin fnsku msku sku productName quantity")
                except LingxingClientError as error:
                    sta_status = "unavailable"
                    warn(shipment, "sta_detail", "unavailable", error)
        if "logistics" in include or "sta_detail" in include:
            shipment["logistics"] = _logistics(list_row, sta_row, sta_status)
        if "boxes" in include:
            if shipment["is_sta"] == "0" and id_counts[shipment["shipment_id"]] != 1:
                warn(shipment, "boxes", "ambiguous_shipment_id")
            else:
                try:
                    shipment["boxes"] = _boxes(client, shipment)
                except LingxingClientError as error:
                    warn(shipment, "boxes", "unavailable", error)
        if "receipts" in include:
            if id_counts[shipment["shipment_id"]] != 1:
                warn(shipment, "receipts", "ambiguous_shipment_id")
            else:
                receipt_stores[shipment["sid"]].append(shipment)

    for sid, group in receipt_stores.items():
        matching = {shipment["shipment_id"]: {} for shipment in group}
        try:
            page = client.paged_post_detailed(
                RECEIPTS, {"sid": sid, "fba_shipment_id": list(matching)}, page_size=100, strict_data_list=True,
            )
            if page.total is not None and len(page.rows) < page.total:
                raise LingxingRequestError("到货流水分页提前结束", endpoint=RECEIPTS)
            # Upstream sid echoes the request; it is not the shipment's store.
            for row in _rows(page.rows):
                shipment_id = row.get("fba_shipment_id")
                if not isinstance(shipment_id, str) or shipment_id not in matching:
                    continue
                md5, index = row.get("unique_md5"), row.get("unique_index")
                if not isinstance(md5, str) or not md5 or not re.fullmatch(r"[0-9]+", str(index)):
                    raise LingxingRequestError("到货流水缺少唯一标识", endpoint=RECEIPTS)
                key = (md5, int(index))
                previous = matching[shipment_id].setdefault(key, row)
                if previous != row:
                    raise LingxingRequestError("到货流水唯一标识对应了不同记录", endpoint=RECEIPTS)
            for shipment in group:
                rows = list(matching[shipment["shipment_id"]].values())
                receipts = _preview(rows, "received_date received_date_locale fnsku sku quantity fulfillment_center_id")
                receipts["net_received"] = _sum_units(rows, "quantity") if rows else None
                shipment["receipts"] = receipts
        except LingxingClientError as error:
            for shipment in group:
                warn(shipment, "receipts", "unavailable", error)
        except (TypeError, ValueError, OverflowError):
            for shipment in group:
                warn(shipment, "receipts", "invalid_response")
    return {
        "ok": True, "data": shipments, "warnings": warnings,
        "meta": {"endpoint": LIST, "offset": offset, "next_offset": next_offset if has_more else None,
                 "upstream_total": total, "returned_count": len(shipments), "skipped_awd": skipped_awd,
                 "unmatched_shipment_ids": sorted(requested_ids - {key[1] for key in seen}) if not has_more and not offset else None},
    }
