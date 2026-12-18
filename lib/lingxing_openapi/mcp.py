"""Minimal MCP implementation for LingXing OpenAPI tools."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from .ad_management import (
    AD_MANAGEMENT_TOOL_SPECS, AD_MANAGEMENT_BATCH_LIMITS, AD_MANAGEMENT_ITEM_SCHEMAS,
    AD_MANAGEMENT_PROFILE_FIELDS, AD_OPERATION_LOGS_ENDPOINT, AdManagementRequest, AdManagementToolSpec,
)
from .audit import MCPAuditLogger, build_audit_event, report_audit_write_failure, should_emit_audit_event
from .auth import AuthMatch, BearerAuthConfig, load_bearer_auth_config
from .client import openapi_request_budget, openapi_request_guard, rate_limit_policy_for_endpoint, rate_limit_runtime_settings
from .endpoint_specs import ALL_ENDPOINT_SPECS, ENDPOINT_SPECS_BY_NAME
from .erp_scope import ERPScopeRefresh
from .errors import LingxingClientError, LingxingConfigError, public_erp_error, scoped_erp_error_view
from . import finance_settlement
from . import finance_order_details as finance_orders
from . import amazon_fbm_orders as fbm_orders
from .multi_channel_orders import MultiChannelOrderQuery
from .fba_shipments import FBA_SHIPMENT_ENDPOINTS
from .fba_shipments import SECTIONS as FBA_SHIPMENT_SECTIONS
from .fba_shipments import STATUSES as FBA_SHIPMENT_STATUSES
from .report_access import ReportAccess
from .services import LingxingOpenAPIService


SERVER_NAME = "lingxing-openapi"
SERVER_VERSION = "0.3.0"
PROTOCOL_VERSION = "2024-11-05"
ROLE_TOOL_MAP_ENV = "LINGXING_MCP_ROLE_TOOLS"
BASE_ROLE_TOOL_NAMES = {
    "lingxing_health_check",
    "lingxing_smoke_check",
    "lingxing_rate_limit_policy",
}
OPERATIONS_AD_TOOL_NAMES = {
    "lingxing_ad_accounts",
    "lingxing_ads_portfolios",
    "lingxing_ads_sb_ad_groups",
    "lingxing_ads_sb_campaign_report",
    "lingxing_ads_sb_campaigns",
    "lingxing_ads_sb_creative_report",
    "lingxing_ads_sb_creatives",
    "lingxing_ads_sb_negative_keywords",
    "lingxing_ads_sb_negative_targets",
    "lingxing_ads_sb_purchased_asin_report",
    "lingxing_ads_sb_targets",
    "lingxing_ads_sd_ad_groups",
    "lingxing_ads_sd_campaign_report",
    "lingxing_ads_sd_campaigns",
    "lingxing_ads_sd_negative_targets",
    "lingxing_ads_sd_product_ad_report",
    "lingxing_ads_sd_product_ads",
    "lingxing_ads_sd_target_report",
    "lingxing_ads_sd_targets",
    "lingxing_ads_sp_ad_groups",
    "lingxing_ads_sp_campaign_report",
    "lingxing_ads_sp_campaigns",
    "lingxing_ads_sp_keyword_report",
    "lingxing_ads_sp_keywords",
    "lingxing_ads_sp_negative_targets_or_keywords",
    "lingxing_ads_sp_product_ad_report",
    "lingxing_ads_sp_product_ads",
    "lingxing_ads_sp_search_term_report",
    "lingxing_ads_sp_target_report",
    "lingxing_ads_sp_targets",
    "lingxing_asin_ads_daily_rollup",
    "lingxing_exp_ads_sb_ad_group_report",
    "lingxing_exp_ads_sb_campaign_placement_report",
    "lingxing_exp_ads_sb_keyword_placement_report",
    "lingxing_exp_ads_sb_search_term_report",
    "lingxing_exp_ads_sb_target_report",
    "lingxing_exp_ads_sd_ad_group_report",
    "lingxing_exp_ads_sd_match_target_report",
    "lingxing_exp_ads_sp_ad_group_report",
    "lingxing_exp_ads_sp_placement_report",
    "lingxing_exp_ads_sp_purchased_asin_report",
} | {spec.tool_name for spec in AD_MANAGEMENT_TOOL_SPECS} | {"lingxing_ads_operation_logs"}
REPORT_ACCESS_TOOL_NAMES = {
    "lingxing_source_transaction",
    "lingxing_report_export_create",
    "lingxing_report_export_query",
    "lingxing_report_export_download",
    "lingxing_report_export_refresh_url",
}
ERP_SCOPED_ROLES = {"operations", "finance"}
REPORT_EXPORT_TOOLS = REPORT_ACCESS_TOOL_NAMES - {"lingxing_source_transaction"}
STORE_SCOPE_EXCEPTIONS = {
    "lingxing_health_check",
    "lingxing_rate_limit_policy",
    "lingxing_marketplaces",
    "lingxing_order_details",
    "lingxing_local_product_costs",
    "lingxing_seller_lists",
    "lingxing_ad_accounts",
}
OPERATIONS_TOOL_NAMES = BASE_ROLE_TOOL_NAMES | {
    "lingxing_seller_lists",
    "lingxing_marketplaces",
    "lingxing_order_details",
    "lingxing_order_lists",
    fbm_orders.TOOL_NAME,
    "lingxing_asin_product_snapshot",
    "lingxing_product_search",
    "lingxing_fba_warehouse_detail",
    "lingxing_amazon_listing",
    "lingxing_local_product_costs",
    "lingxing_product_performance",
    "lingxing_profit_report_order_list",
    "lingxing_multi_channel_orders",
    "lingxing_fba_shipments",
    "lingxing_shipment_settlement_report",
    "lingxing_sales_outbound_orders",
    "lingxing_refund_orders",
    "lingxing_return_analysis",
    "lingxing_voice_of_buyer",
} | OPERATIONS_AD_TOOL_NAMES | REPORT_ACCESS_TOOL_NAMES
DEFAULT_ROLE_TOOL_NAMES: dict[str, set[str]] = {
    "minimal": BASE_ROLE_TOOL_NAMES
    | {
        "lingxing_seller_lists",
        "lingxing_marketplaces",
        "lingxing_order_details",
        "lingxing_order_lists",
        "lingxing_asin_product_snapshot",
        "lingxing_product_search",
        "lingxing_fba_warehouse_detail",
        "lingxing_amazon_listing",
        "lingxing_local_product_costs",
        "lingxing_product_performance",
        "lingxing_finance_report_asin",
    },
    "operations": OPERATIONS_TOOL_NAMES,
    "finance": BASE_ROLE_TOOL_NAMES
    | {
        finance_settlement.TOOL_NAME,
        finance_orders.TOOL_NAME,
        "lingxing_store_sales",
        "lingxing_profit_seller",
        "lingxing_profit_asin",
        "lingxing_finance_report_asin",
        "lingxing_local_product_costs",
        "lingxing_fba_stock_aggregate",
        "lingxing_exp_finance_report_seller",
        "lingxing_seller_lists",
        "lingxing_order_details",
        "lingxing_fba_warehouse_detail",
        "lingxing_fba_stock_detail",
        "lingxing_shipment_settlement_report",
        "lingxing_sales_outbound_orders",
        "lingxing_profit_report_order_list",
    }
    | REPORT_ACCESS_TOOL_NAMES,
}
LEGACY_OPERATIONS_ROLES = {"restricted_operations", "restricted_ops", "limited_operations", "limited_ops"}
ROLE_ALIASES = {
    "legacy": "minimal",
    "base": "minimal",
    "readonly": "minimal",
    "read_only": "minimal",
    "minimum": "minimal",
    "operation": "operations",
    "ops": "operations",
    **dict.fromkeys(LEGACY_OPERATIONS_ROLES, "operations"),
    "financial": "finance",
}
CORS_ALLOW_HEADERS = ", ".join(
    [
        "Authorization",
        "Content-Type",
        "Accept",
        "CF-Access-Client-Id",
        "CF-Access-Client-Secret",
        "Mcp-Session-Id",
        "Last-Event-ID",
        "X-Mcp-Audit-Id",
    ]
)
MAX_HTTP_BODY_BYTES = 16 * 1024 * 1024


MANUAL_TOOL_RATE_LIMIT_ENDPOINTS: dict[str, tuple[str, ...]] = {
    "lingxing_health_check": ("/api/auth-server/oauth/access-token",),
    "lingxing_rate_limit_policy": (),
    "lingxing_seller_lists": ("/erp/sc/data/seller/lists", "/erp/sc/data/seller/allMarketplace"),
    "lingxing_marketplaces": ("/erp/sc/data/seller/allMarketplace",),
    "lingxing_store_sales": ("/erp/sc/data/sales_report/sales",),
    "lingxing_asin_daily_lists": ("/erp/sc/data/sales_report/asinDailyLists",),
    "lingxing_order_lists": ("/erp/sc/data/mws/orders",),
    "lingxing_order_details": ("/erp/sc/data/mws/orderDetail", "/erp/sc/data/seller/lists", "/erp/sc/data/seller/allMarketplace"),
    "lingxing_multi_channel_orders": (
        "/order/amzod/api/orderList",
        "/order/amzod/api/orderDetails/productInformation",
        "/order/amzod/api/orderDetails/logisticsInformation",
        "/order/amzod/api/orderDetails/returnInformation",
        "/basicOpen/openapi/salesOrder/multi-channel/list/transaction",
    ),
    "lingxing_shipment_settlement_report": (
        "/erp/sc/data/seller/lists",
        "/erp/sc/data/seller/allMarketplace",
        "/cost/center/api/settlement/report",
    ),
    "lingxing_sales_outbound_orders": (
        "/erp/sc/data/seller/lists",
        "/erp/sc/data/seller/allMarketplace",
        "/erp/sc/routing/wms/order/wmsOrderList",
    ),
    "lingxing_promotion_listing": ("/basicOpen/promotion/listingList",),
    "lingxing_promotion_sec_kill": ("/basicOpen/promotionalActivities/secKill/list",),
    "lingxing_promotion_manage": ("/basicOpen/promotionalActivities/manage/list",),
    "lingxing_promotion_vip_discount": ("/basicOpen/promotionalActivities/vipDiscount/list",),
    "lingxing_promotion_coupon": ("/basicOpen/promotionalActivities/coupon/list",),
    "lingxing_resolve_daily_promotions": (
        "/basicOpen/promotion/listingList",
        "/basicOpen/promotionalActivities/secKill/list",
        "/basicOpen/promotionalActivities/manage/list",
        "/basicOpen/promotionalActivities/vipDiscount/list",
        "/basicOpen/promotionalActivities/coupon/list",
    ),
    "lingxing_asin_product_snapshot": (
        "/basicOpen/openapi/storage/fbaWarehouseDetail",
        "/bd/productPerformance/openApi/asinList",
        "/erp/sc/routing/data/local_inventory/productList",
    ),
    "lingxing_product_search": (
        "/erp/sc/data/seller/lists",
        "/erp/sc/data/seller/allMarketplace",
        "/bd/productPerformance/openApi/asinList",
    ),
    "lingxing_local_product_costs": ("/erp/sc/routing/data/local_inventory/productList",),
    "lingxing_smoke_check": (
        "/erp/sc/data/seller/lists",
        "/erp/sc/data/seller/allMarketplace",
        "/erp/sc/data/sales_report/sales",
        "/erp/sc/data/mws/orders",
        "/basicOpen/promotion/listingList",
        "/basicOpen/baseData/account/list",
        "/pb/openapi/newad/spProductAdReports",
        "/pb/openapi/newad/sdProductAdReports",
        "/pb/openapi/newad/hsaPurchasedAsinReports",
        "/bd/profit/statistics/open/seller/list",
        "/erp/sc/data/mws_report/allOrders",
        "/erp/sc/data/mws_report/manageInventory",
    ),
    "lingxing_ad_accounts": ("/basicOpen/baseData/account/list",),
    "lingxing_report_export_create": ("/basicOpen/report/create/reportExportTask",),
    "lingxing_report_export_query": ("/basicOpen/report/query/reportExportTask",),
    "lingxing_report_export_refresh_url": ("/basicOpen/report/amazonReportExportTask",),
    "lingxing_report_export_download": (
        "/basicOpen/report/query/reportExportTask",
        "/basicOpen/report/amazonReportExportTask",
    ),
    "lingxing_asin_ads_daily_rollup": (
        "/basicOpen/baseData/account/list",
        "/pb/openapi/newad/hsaProductAds",
        "/pb/openapi/newad/spProductAdReports",
        "/pb/openapi/newad/sdProductAdReports",
        "/pb/openapi/newad/hsaPurchasedAsinReports",
        "/pb/openapi/newad/listHsaProductAdReport",
    ),
    "lingxing_asin_weekly_rollup": (
        "/erp/sc/data/sales_report/sales",
        "/basicOpen/baseData/account/list",
        "/pb/openapi/newad/hsaProductAds",
        "/pb/openapi/newad/spProductAdReports",
        "/pb/openapi/newad/sdProductAdReports",
        "/pb/openapi/newad/hsaPurchasedAsinReports",
        "/pb/openapi/newad/listHsaProductAdReport",
        "/basicOpen/promotion/listingList",
        "/basicOpen/promotionalActivities/secKill/list",
        "/basicOpen/promotionalActivities/manage/list",
        "/basicOpen/promotionalActivities/vipDiscount/list",
        "/basicOpen/promotionalActivities/coupon/list",
    ),
    "lingxing_ads_operation_logs": (AD_OPERATION_LOGS_ENDPOINT,),
}
for _ad_management_spec in AD_MANAGEMENT_TOOL_SPECS:
    MANUAL_TOOL_RATE_LIMIT_ENDPOINTS[_ad_management_spec.tool_name] = (_ad_management_spec.endpoint,)


def _normalize_role(role: str | None) -> str:
    normalized = str(role or "").strip()
    if not normalized:
        return ""
    lowered = normalized.lower().replace("-", "_")
    return ROLE_ALIASES.get(normalized, ROLE_ALIASES.get(lowered, lowered))


def _split_tool_names(value: Any) -> set[str]:
    if isinstance(value, str):
        normalized = value.replace("\n", ",").replace(";", ",")
        return {item.strip() for item in normalized.split(",") if item.strip()}
    if isinstance(value, list):
        return {str(item).strip() for item in value if str(item).strip()}
    raise LingxingConfigError(f"{ROLE_TOOL_MAP_ENV} role value must be a list, string, or null")


def _role_tool_names_from_env() -> dict[str, set[str]]:
    mapping = {role: set(tool_names) for role, tool_names in DEFAULT_ROLE_TOOL_NAMES.items()}
    raw_value = os.getenv(ROLE_TOOL_MAP_ENV, "").strip()
    if raw_value:
        try:
            payload = json.loads(raw_value)
        except json.JSONDecodeError as exc:
            raise LingxingConfigError(f"{ROLE_TOOL_MAP_ENV} must be a JSON object") from exc
        if not isinstance(payload, dict):
            raise LingxingConfigError(f"{ROLE_TOOL_MAP_ENV} must be a JSON object")
        for role, tool_names in payload.items():
            # Legacy token roles still work, but their old override must not replace the unified role.
            if role.strip().lower().replace("-", "_") in LEGACY_OPERATIONS_ROLES:
                continue
            normalized_role = _normalize_role(str(role))
            if not normalized_role:
                continue
            if tool_names is None:
                mapping[normalized_role] = BASE_ROLE_TOOL_NAMES | set(DEFAULT_ROLE_TOOL_NAMES.get(normalized_role, set()))
            else:
                mapping[normalized_role] = BASE_ROLE_TOOL_NAMES | _split_tool_names(tool_names)
    mapping.setdefault("minimal", set(DEFAULT_ROLE_TOOL_NAMES["minimal"]))
    return mapping


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _optional_int(args: dict[str, Any], key: str) -> int | None:
    value = args.get(key)
    if value in (None, ""):
        return None
    return int(value)


def _required_int(args: dict[str, Any], key: str) -> int:
    value = _optional_int(args, key)
    if value is None:
        raise LingxingConfigError(f"缺少必要参数: {key}")
    return value


def _optional_bool(args: dict[str, Any], key: str, default: bool = False) -> bool:
    value = args.get(key)
    if value in (None, ""):
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _required_text(args: dict[str, Any], key: str) -> str:
    value = str(args.get(key) or "").strip()
    if not value:
        raise LingxingConfigError(f"缺少必要参数: {key}")
    return value


def _list_of_ints(args: dict[str, Any], key: str) -> list[int] | None:
    value = args.get(key)
    if value in (None, ""):
        return None
    if isinstance(value, list):
        return [int(item) for item in value]
    return [int(value)]


def _listify_strings(value: Any) -> list[str]:
    if value in (None, ""):
        return []
    if isinstance(value, list):
        return [str(item) for item in value]
    return [str(value)]


def _listify_objects(args: dict[str, Any], key: str) -> list[dict[str, Any]]:
    value = args.get(key)
    if not isinstance(value, list) or not value:
        raise LingxingConfigError(f"缺少必要数组参数: {key}")
    rows: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise LingxingConfigError(f"{key} 必须是对象数组")
        rows.append(dict(item))
    return rows


def _ad_management_schema(spec: AdManagementToolSpec) -> dict[str, Any]:
    properties: dict[str, Any] = {
        "sid": {"type": "integer", "description": "领星店铺 sid；sid 和 profile_id 至少传一个，建议传 sid。"},
        "profile_id": {"type": "integer", "description": "广告 Profile ID；传入时优先使用。"},
        "dry_run": {"type": "boolean", "default": True, "description": "默认 true；true 时只返回待提交请求体，不调用领星写接口。"},
        "confirm": {"type": "boolean", "default": False, "description": "执行写入必须显式传 true；否则只返回计划。"},
    }
    required: list[str] = []
    if spec.item_arg:
        properties[spec.item_arg] = {
            "type": "array",
            "items": AD_MANAGEMENT_ITEM_SCHEMAS[spec.tool_name],
            "minItems": 1,
            "description": f"官方 {spec.body_key} 对象数组，字段按领星 API 文档传入。",
        }
        if spec.tool_name in AD_MANAGEMENT_BATCH_LIMITS:
            properties[spec.item_arg]["maxItems"] = AD_MANAGEMENT_BATCH_LIMITS[spec.tool_name]
        required.append(spec.item_arg)
    for arg_name in spec.required_args:
        properties[arg_name] = {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": AD_MANAGEMENT_BATCH_LIMITS[spec.tool_name],
            "description": "官方必填数组字段，字段名保持领星 API 文档命名。",
        }
        required.append(arg_name)
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def _validate_ad_argument(value: Any, schema: dict[str, Any], path: str) -> None:
    kind = schema.get("type")
    valid = {
        "object": isinstance(value, dict), "array": isinstance(value, list),
        "string": isinstance(value, str), "integer": type(value) is int,
        "number": type(value) in (int, float), "boolean": type(value) is bool,
    }
    if kind and not valid[kind]:
        raise LingxingConfigError(f"{path} 必须为 {kind}")
    if isinstance(value, float) and not math.isfinite(value):
        raise LingxingConfigError(f"{path} 必须为有限数值")
    if "enum" in schema and value not in schema["enum"]:
        raise LingxingConfigError(f"{path} 不在官方允许的枚举范围内")
    if kind == "string" and len(value.strip()) < schema.get("minLength", 0):
        raise LingxingConfigError(f"{path} 不得为空")
    if kind == "array":
        if len(value) < schema.get("minItems", 0) or ("maxItems" in schema and len(value) > schema["maxItems"]):
            raise LingxingConfigError(f"{path} 数组长度不符合官方限制")
        for index, item in enumerate(value):
            _validate_ad_argument(item, schema.get("items", {}), f"{path}[{index}]")
    if kind == "object":
        for name in schema.get("required", []):
            if name not in value:
                raise LingxingConfigError(f"缺少必要参数: {path}.{name}")
        properties = schema.get("properties", {})
        for name, item in value.items():
            if name in properties:
                _validate_ad_argument(item, properties[name], f"{path}.{name}")
            elif schema.get("additionalProperties") is False:
                raise LingxingConfigError(f"不支持的参数: {path}.{name}")


def _operation_logs_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "sid": {"type": "integer"},
            "log_source": {"type": "string", "description": "all / erp / amazon。"},
            "sponsored_type": {"type": "string", "description": "sp / sb / sd。"},
            "operate_type": {
                "type": "string",
                "description": "campaigns / adGroups / productAds / keywords / negativeKeywords / targets / negativeTargets / profiles。",
            },
            "start_date": {"type": "string"},
            "end_date": {"type": "string"},
            "offset": {"type": "integer"},
            "length": {"type": "integer"},
        },
        "required": ["sid", "log_source", "sponsored_type", "operate_type", "start_date", "end_date"],
        "additionalProperties": False,
    }


def _unique_endpoints(endpoints: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    values: list[str] = []
    for endpoint in endpoints:
        text = str(endpoint or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        values.append(text)
    return tuple(values)


def _rate_limit_description(endpoints: tuple[str, ...]) -> str:
    endpoints = _unique_endpoints(endpoints)
    if not endpoints:
        return "限流：本工具不直接调用领星业务 OpenAPI，或仅返回本地网关策略；客户端可并发调用，但不应把它作为业务查询循环。"
    if len(endpoints) == 1:
        policy = rate_limit_policy_for_endpoint(endpoints[0])
        return (
            f"限流：endpoint {policy['endpoint']}，"
            f"{policy['rate_per_second']:g} req/s，burst {policy['burst']}，来源 {policy['source']}；"
            f"{policy['client_guidance']}"
        )
    policies = [rate_limit_policy_for_endpoint(endpoint) for endpoint in endpoints]
    strict = min(policies, key=lambda item: (float(item['rate_per_second']), int(item['burst'])))
    return (
        f"限流：聚合工具，涉及 {len(policies)} 个 endpoint；最严格为 {strict['endpoint']} "
        f"{strict['rate_per_second']:g} req/s，burst {strict['burst']}；"
        "客户端应按 endpoint 分组排队，避免并发拆分同类查询；完整策略可调用 lingxing_rate_limit_policy。"
    )


@dataclass
class ToolDefinition:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], dict[str, Any]]
    rate_limit_endpoints: tuple[str, ...] = ()

    def as_mcp_tool(self) -> dict[str, Any]:
        description = f"{self.description}\n{_rate_limit_description(self.rate_limit_endpoints)}"
        return {
            "name": self.name,
            "description": description,
            "inputSchema": self.input_schema,
        }


class LingxingMCPApplication:
    """Tool registry and JSON-RPC dispatcher."""

    def __init__(
        self, service: LingxingOpenAPIService | None = None, *, erp_scope: ERPScopeRefresh | None = None,
    ) -> None:
        self.service = service or LingxingOpenAPIService()
        self.report_access = ReportAccess()
        self.erp_scope = erp_scope
        self.finance_settlement_scope: finance_settlement.FinanceSettlementScope | None = None
        self.finance_orders: finance_orders.FinanceOrderDetails | None = None
        self.tools = self._build_tools()
        self.role_tool_names = _role_tool_names_from_env()

    def _run_ad_management_tool(self, spec: AdManagementToolSpec, args: dict[str, Any]) -> dict[str, Any]:
        _validate_ad_argument(args, _ad_management_schema(spec), "参数")
        body: dict[str, Any] = {}
        sid = _optional_int(args, "sid")
        profile_id = _optional_int(args, "profile_id")
        if sid is None and profile_id is None:
            raise LingxingConfigError("广告管理工具必须传 sid 或 profile_id")
        if sid is not None:
            body["sid"] = sid
        if profile_id is not None:
            body[AD_MANAGEMENT_PROFILE_FIELDS.get(spec.tool_name, "profileId")] = profile_id
        if spec.item_arg and spec.body_key:
            body[spec.body_key] = _listify_objects(args, spec.item_arg)
            if spec.tool_name in {"lingxing_ads_update_sp_keyword", "lingxing_ads_update_sp_target"}:
                if any(row.get("state") in (None, "") and row.get("bid") is None for row in body[spec.body_key]):
                    raise LingxingConfigError("state 和 bid 不能同时为空")
            if any(row.get("isBaseValue") == 1 and row.get("baseType") in (1, "1") and row.get("baseValue") in (None, "") for row in body[spec.body_key]):
                raise LingxingConfigError("调整固定基准值时必须提供 baseValue")
        for arg_name in spec.required_args:
            values = _listify_strings(args.get(arg_name))
            if not values:
                raise LingxingConfigError(f"缺少必要数组参数: {arg_name}")
            body[arg_name] = values
        return self.service.ads_management_apply(
            AdManagementRequest(
                tool_name=spec.tool_name,
                endpoint=spec.endpoint,
                docs_path=spec.docs_path,
                body=body,
                dry_run=_optional_bool(args, "dry_run", True),
                confirm=_optional_bool(args, "confirm", False),
            )
        )

    def _build_tools(self) -> dict[str, ToolDefinition]:
        tools = {
            fbm_orders.TOOL_NAME: ToolDefinition(
                name=fbm_orders.TOOL_NAME,
                description="只读查询亚马逊 FBM 自发货订单管理列表和详情。默认按订购时间；delivery_time 按 ERP 发货时间筛选已发货订单，非平台标发。详情使用已授权列表返回的订单引用。",
                input_schema=fbm_orders.SCHEMA,
                handler=lambda _: self._call_fbm_orders({}, None),
                rate_limit_endpoints=(fbm_orders.LIST_ENDPOINT, fbm_orders.DETAIL_ENDPOINT,
                                      fbm_orders.STORE_ENDPOINT, fbm_orders.DELIVERY_ENDPOINT),
            ),
            finance_orders.TOOL_NAME: ToolDefinition(
                name=finance_orders.TOOL_NAME,
                description="财务读取授权店铺的多平台结算利润订单明细，或导出 Excel 并查看进度。",
                input_schema=finance_orders.SCHEMA,
                handler=lambda _: self._call_finance_orders({}, None),
                rate_limit_endpoints=(finance_settlement.PROFIT_ENDPOINT,),
            ),
            finance_settlement.TOOL_NAME: ToolDefinition(
                name=finance_settlement.TOOL_NAME,
                description="财务按结算日期查询单个已获 ERP 授权的 TikTok、Shopify 或 Walmart 店铺的结算利润汇总。",
                input_schema=finance_settlement.SCHEMA,
                handler=lambda _: self._call_finance_settlement({}, None),
                rate_limit_endpoints=(finance_settlement.PROFIT_ENDPOINT,),
            ),
            "lingxing_health_check": ToolDefinition(
                name="lingxing_health_check",
                description="检查领星环境变量、token 状态和基础连通性，不拉业务数据。",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                handler=lambda _: self.service.health_check(),
            ),
            "lingxing_rate_limit_policy": ToolDefinition(
                name="lingxing_rate_limit_policy",
                description="返回当前 MCP 工具到领星 OpenAPI endpoint 的限流政策，供客户端 agent 在调用前按 endpoint 自主排队。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "tool_name": {"type": "string", "description": "可选；只查询某一个 MCP 工具的限流策略。"},
                    },
                    "additionalProperties": False,
                },
                handler=lambda args: self.rate_limit_policy(
                    tool_name=str(args.get("tool_name") or "").strip() or None
                ),
            ),
            "lingxing_seller_lists": ToolDefinition(
                name="lingxing_seller_lists",
                description="获取亚马逊店铺列表，返回 sid、店铺名、站点、时区等信息；可按状态或站点过滤。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "status": {"type": "integer", "description": "店铺状态过滤，按领星 seller/lists 返回的 status 值匹配。"},
                        "marketplace": {"type": "string", "description": "站点代码过滤，例如 US、UK、DE、JP。"},
                    },
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.seller_lists(
                    status=_optional_int(args, "status"),
                    marketplace=str(args.get("marketplace") or "").strip() or None,
                ),
            ),
            "lingxing_marketplaces": ToolDefinition(
                name="lingxing_marketplaces",
                description="返回领星市场列表，并补充站点时区映射。",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                handler=lambda _: self.service.marketplaces(),
            ),
            "lingxing_store_sales": ToolDefinition(
                name="lingxing_store_sales",
                description="按店铺和日期范围拉取 StoreSales，并自动合并分页。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "sid": {"type": "integer"},
                        "start_date": {"type": "string"},
                        "end_date": {"type": "string"},
                    },
                    "required": ["sid", "start_date", "end_date"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.store_sales(
                    _required_int(args, "sid"),
                    _required_text(args, "start_date"),
                    _required_text(args, "end_date"),
                ),
            ),
            "lingxing_asin_daily_lists": ToolDefinition(
                name="lingxing_asin_daily_lists",
                description="按店铺、日期和指标类型拉取 AsinDailyLists。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "sid": {"type": "integer"},
                        "event_date": {"type": "string"},
                        "metric_type": {"type": "integer"},
                        "asin_type": {"type": "integer"},
                    },
                    "required": ["sid", "event_date", "metric_type"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.asin_daily_lists(
                    _required_int(args, "sid"),
                    _required_text(args, "event_date"),
                    _required_int(args, "metric_type"),
                    asin_type=_optional_int(args, "asin_type") or 1,
                ),
            ),
            "lingxing_order_lists": ToolDefinition(
                name="lingxing_order_lists",
                description="按店铺与时间窗口拉取订单列表 Orderlists，并自动合并分页。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "sid": {"type": "integer"},
                        "start_date": {"type": "string"},
                        "end_date": {"type": "string"},
                        "date_type": {"type": "integer"},
                    },
                    "required": ["sid", "start_date", "end_date"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.orders(
                    _required_int(args, "sid"),
                    _required_text(args, "start_date"),
                    _required_text(args, "end_date"),
                    date_type=_optional_int(args, "date_type") or 1,
                ),
            ),
            "lingxing_order_details": ToolDefinition(
                name="lingxing_order_details",
                description="按亚马逊订单号查询订单详情，支持单个或多个订单号；多个订单号会按领星接口上限每 200 个自动分批请求。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "order_id": {"type": "string", "description": "单个亚马逊订单号；也可用英文逗号、中文逗号、分号或换行分隔多个订单号。"},
                        "order_ids": {"type": "array", "items": {"type": "string"}, "description": "亚马逊订单号列表。"},
                    },
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.order_details(
                    order_id=str(args.get("order_id") or "").strip() or None,
                    order_ids=_listify_strings(args.get("order_ids")),
                ),
            ),
            "lingxing_fba_shipments": ToolDefinition(
                name="lingxing_fba_shipments",
                description=(
                    "按店铺和货件创建日期查询亚马逊 FBA 货件，默认返回状态与发货/签收摘要。"
                    "可按货件单号、状态、修改日期过滤；按需展开商品签收差额、参考编号和物流、STA 详情、装箱和到货流水。"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "sids": {"type": "array", "minItems": 1, "items": {"type": "integer", "minimum": 1}},
                        "start_date": {"type": "string", "format": "date", "description": "创建日期起点，包含当天。"},
                        "end_date": {"type": "string", "format": "date", "description": "创建日期终点，不包含当天。"},
                        "shipment_ids": {"type": "array", "maxItems": 50, "items": {"type": "string"}},
                        "shipment_statuses": {"type": "array", "items": {"type": "string", "enum": list(FBA_SHIPMENT_STATUSES)}},
                        "updated_start_date": {"type": "string", "format": "date", "description": "修改日期起点，和终点成对使用。"},
                        "updated_end_date": {"type": "string", "format": "date", "description": "修改日期终点，不包含当天。"},
                        "include": {
                            "type": "array", "items": {"type": "string", "enum": list(FBA_SHIPMENT_SECTIONS)},
                            "description": (
                                "items 含逐商品行签收差额，不合并同 SKU；logistics 含参考编号、地址摘要和追踪单据，不增加上游请求。"
                                "STA 详情、装箱或到货流水要求指定 1 至 10 个货件单号。"
                            ),
                        },
                        "offset": {"type": "integer", "minimum": 0, "default": 0},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
                    },
                    "required": ["sids", "start_date", "end_date"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.fba_shipments(args),
                rate_limit_endpoints=FBA_SHIPMENT_ENDPOINTS,
            ),
            "lingxing_multi_channel_orders": ToolDefinition(
                name="lingxing_multi_channel_orders",
                description=(
                    "查询亚马逊多渠道订单列表，按店铺 sid、日期范围和订单状态过滤；可选补充商品、物流、交易明细、退换货详情。"
                    "为避免领星默认拉取最近 6 个月，本工具强制要求 start_date/end_date。"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "sids": {
                            "type": "array",
                            "items": {"type": "integer"},
                            "description": "领星店铺 sid 列表，至少 1 个。",
                            "minItems": 1,
                        },
                        "start_date": {"type": "string", "description": "订购时间或修改时间开始日期，YYYY-MM-DD。"},
                        "end_date": {"type": "string", "description": "订购时间或修改时间结束日期，YYYY-MM-DD。"},
                        "date_type": {"type": "integer", "description": "查询日期类型：1 订购时间，2 订单修改时间；默认 1。"},
                        "order_status": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "订单状态枚举，需使用官方大写值，例如 NEW、PROCESSING、COMPLETE、CANCELLED。",
                        },
                        "amazon_order_id": {"type": "string", "description": "可选；在列表结果返回后按亚马逊订单号精确过滤。"},
                        "seller_fulfillment_order_id": {"type": "string", "description": "可选；在列表结果返回后按卖家订单号精确过滤。"},
                        "include_product_detail": {"type": "boolean", "description": "是否补充商品详情，默认 false。"},
                        "include_logistics_detail": {"type": "boolean", "description": "是否补充物流详情，默认 false。"},
                        "include_transaction_detail": {"type": "boolean", "description": "是否逐单补充交易明细，默认 false；该接口 1 req/s，订单多时会较慢。"},
                        "include_return_detail": {"type": "boolean", "description": "是否补充退换货详情，默认 false。"},
                        "page_size": {"type": "integer", "description": "分页大小，1 到 1000，默认 200。"},
                        "max_records": {"type": "integer", "description": "最多拉取记录数，1 到 5000，默认 1000。"},
                    },
                    "required": ["sids", "start_date", "end_date"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.multi_channel_orders(
                    MultiChannelOrderQuery(
                        sids=_list_of_ints(args, "sids") or [],
                        start_date=_required_text(args, "start_date"),
                        end_date=_required_text(args, "end_date"),
                        date_type=_optional_int(args, "date_type") or 1,
                        order_status=_listify_strings(args.get("order_status")) or None,
                        amazon_order_id=str(args.get("amazon_order_id") or "").strip() or None,
                        seller_fulfillment_order_id=str(args.get("seller_fulfillment_order_id") or "").strip() or None,
                        include_product_detail=_optional_bool(args, "include_product_detail", False),
                        include_logistics_detail=_optional_bool(args, "include_logistics_detail", False),
                        include_transaction_detail=_optional_bool(args, "include_transaction_detail", False),
                        include_return_detail=_optional_bool(args, "include_return_detail", False),
                        page_size=_optional_int(args, "page_size") or 200,
                        max_records=_optional_int(args, "max_records") or 1000,
                    )
                ),
            ),
            "lingxing_shipment_settlement_report": ToolDefinition(
                name="lingxing_shipment_settlement_report",
                description=(
                    "通过领星 OpenAPI 查询亚马逊发货与结算差异数据。可传 sids 或 amazon_seller_ids 定向查询；"
                    "两者都不传时，一次 MCP 调用自动覆盖全部启用中的亚马逊店铺；服务端按站点分组请求，"
                    "并按官方每页 1000 条限制合并全部分页，避免跨站点混合数组返回空结果。"
                    "默认 time_type=04，按结算时间筛选。默认只返回摘要预览；生成 Excel 时由本地导出器使用 response_mode=full，"
                    "避免把全量 JSON 放入模型上下文。"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "start_date": {"type": "string", "description": "开始日期，YYYY-MM-DD，双闭区间。"},
                        "end_date": {"type": "string", "description": "结束日期，YYYY-MM-DD，双闭区间。"},
                        "sids": {
                            "type": "array",
                            "items": {"type": "integer"},
                            "description": "可选；领星店铺 SID。与 amazon_seller_ids 均不传时查询全部启用店铺。",
                        },
                        "amazon_seller_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "可选；亚马逊 seller_id。服务端自动解析配对 SID。",
                        },
                        "time_type": {
                            "type": "string",
                            "description": "时间类型：01 下单、02 付款、03 发货、04 结算、05 转账、06 更新；默认 04。",
                        },
                        "country_codes": {"type": "array", "items": {"type": "string"}},
                        "order_numbers": {"type": "array", "items": {"type": "string"}},
                        "shipment_numbers": {"type": "array", "items": {"type": "string"}},
                        "custom_numbers": {"type": "array", "items": {"type": "string"}},
                        "mskus": {"type": "array", "items": {"type": "string"}},
                        "skus": {"type": "array", "items": {"type": "string"}},
                        "product_names": {"type": "array", "items": {"type": "string"}},
                        "track_codes": {"type": "array", "items": {"type": "string"}},
                        "fulfillment_type": {"type": "string", "description": "可选；01 表示 FBA，不传表示全部。"},
                        "response_mode": {
                            "type": "string",
                            "enum": ["summary", "full"],
                            "description": "默认 summary，仅返回预览；full 仅供本地 Excel 导出器调用。",
                        },
                        "preview_limit": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 100,
                            "description": "summary 模式预览条数，默认 20。",
                        },
                    },
                    "required": ["start_date", "end_date"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.shipment_settlement_report(
                    _required_text(args, "start_date"),
                    _required_text(args, "end_date"),
                    sids=_list_of_ints(args, "sids"),
                    amazon_seller_ids=_listify_strings(args.get("amazon_seller_ids")),
                    time_type=str(args.get("time_type") or "04").strip() or "04",
                    country_codes=_listify_strings(args.get("country_codes")),
                    order_numbers=_listify_strings(args.get("order_numbers")),
                    shipment_numbers=_listify_strings(args.get("shipment_numbers")),
                    custom_numbers=_listify_strings(args.get("custom_numbers")),
                    mskus=_listify_strings(args.get("mskus")),
                    skus=_listify_strings(args.get("skus")),
                    product_names=_listify_strings(args.get("product_names")),
                    track_codes=_listify_strings(args.get("track_codes")),
                    fulfillment_type=str(args.get("fulfillment_type") or "").strip() or None,
                    response_mode=str(args.get("response_mode") or "summary").strip() or "summary",
                    preview_limit=20 if args.get("preview_limit") is None else int(args["preview_limit"]),
                ),
            ),
            "lingxing_sales_outbound_orders": ToolDefinition(
                name="lingxing_sales_outbound_orders",
                description=(
                    "通过领星 OpenAPI 查询 ERP 销售出库单。可传 sids 或 amazon_seller_ids 定向查询；"
                    "两者都不传时省略官方 sid_arr，一次 MCP 调用查询全部店铺，并按官方每页 200 条限制合并全部分页。"
                    "默认 time_type=stock_delivered_at，按库存流水出库时间筛选。默认只返回摘要预览；"
                    "生成 Excel 时由本地导出器使用 response_mode=full，避免把全量 JSON 放入模型上下文。"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "start_date": {"type": "string", "description": "开始日期，YYYY-MM-DD。"},
                        "end_date": {"type": "string", "description": "结束日期，YYYY-MM-DD。"},
                        "sids": {
                            "type": "array",
                            "items": {"type": "integer"},
                            "description": "可选；领星店铺 SID。与 amazon_seller_ids 均不传时查询全部店铺。",
                        },
                        "amazon_seller_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "可选；亚马逊 seller_id，由服务端解析为官方 sid_arr。",
                        },
                        "time_type": {
                            "type": "string",
                            "description": "create_at、delivered_at、stock_delivered_at 或 update_at；默认 stock_delivered_at。",
                        },
                        "status": {"type": "array", "items": {"type": "integer"}, "description": "出库单状态：1 物流下单、2 待出库、3 已出库、4 已截单。"},
                        "logistics_status": {"type": "array", "items": {"type": "integer"}},
                        "platform_order_numbers": {"type": "array", "items": {"type": "string"}},
                        "system_order_numbers": {"type": "array", "items": {"type": "string"}},
                        "outbound_order_numbers": {"type": "array", "items": {"type": "string"}},
                        "response_mode": {
                            "type": "string",
                            "enum": ["summary", "full"],
                            "description": "默认 summary，仅返回预览；full 仅供本地 Excel 导出器调用。",
                        },
                        "preview_limit": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 100,
                            "description": "summary 模式预览条数，默认 20。",
                        },
                    },
                    "required": ["start_date", "end_date"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.sales_outbound_orders(
                    _required_text(args, "start_date"),
                    _required_text(args, "end_date"),
                    sids=_list_of_ints(args, "sids"),
                    amazon_seller_ids=_listify_strings(args.get("amazon_seller_ids")),
                    time_type=str(args.get("time_type") or "stock_delivered_at").strip() or "stock_delivered_at",
                    status=_list_of_ints(args, "status"),
                    logistics_status=_list_of_ints(args, "logistics_status"),
                    platform_order_numbers=_listify_strings(args.get("platform_order_numbers")),
                    system_order_numbers=_listify_strings(args.get("system_order_numbers")),
                    outbound_order_numbers=_listify_strings(args.get("outbound_order_numbers")),
                    response_mode=str(args.get("response_mode") or "summary").strip() or "summary",
                    preview_limit=20 if args.get("preview_limit") is None else int(args["preview_limit"]),
                ),
            ),
            "lingxing_promotion_listing": ToolDefinition(
                name="lingxing_promotion_listing",
                description="拉取 promotionListingList，用于判断 ASIN 在某个日期窗口是否命中促销。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "sid": {"type": "integer"},
                        "site_date": {"type": "string"},
                        "start_time": {"type": "string"},
                        "end_time": {"type": "string"},
                        "status": {"type": "array", "items": {"type": "integer"}},
                        "product_status": {"type": "array", "items": {"type": "integer"}},
                        "promotion_category": {"type": "array", "items": {"type": "integer"}},
                    },
                    "required": ["sid", "site_date", "start_time", "end_time"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.promotion_listing(
                    _required_int(args, "sid"),
                    _required_text(args, "site_date"),
                    _required_text(args, "start_time"),
                    _required_text(args, "end_time"),
                    status=_list_of_ints(args, "status"),
                    product_status=_list_of_ints(args, "product_status"),
                    promotion_category=_list_of_ints(args, "promotion_category"),
                ),
            ),
            "lingxing_promotion_sec_kill": ToolDefinition(
                name="lingxing_promotion_sec_kill",
                description="拉取秒杀活动列表，并补充 best_deal / lightning_deal 标签。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "sid": {"type": "integer"},
                        "start_date": {"type": "string"},
                        "end_date": {"type": "string"},
                    },
                    "required": ["sid", "start_date", "end_date"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.promotion_sec_kill(
                    _required_int(args, "sid"),
                    _required_text(args, "start_date"),
                    _required_text(args, "end_date"),
                ),
            ),
            "lingxing_promotion_manage": ToolDefinition(
                name="lingxing_promotion_manage",
                description="拉取管理促销列表，并归类 buy_one_get_one / purchase_discount / fixed_price / social_media。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "sid": {"type": "integer"},
                        "start_date": {"type": "string"},
                        "end_date": {"type": "string"},
                    },
                    "required": ["sid", "start_date", "end_date"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.promotion_manage(
                    _required_int(args, "sid"),
                    _required_text(args, "start_date"),
                    _required_text(args, "end_date"),
                ),
            ),
            "lingxing_promotion_vip_discount": ToolDefinition(
                name="lingxing_promotion_vip_discount",
                description="拉取会员折扣/价格折扣列表，并归类 prime_exclusive / all_customers。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "sid": {"type": "integer"},
                        "start_date": {"type": "string"},
                        "end_date": {"type": "string"},
                    },
                    "required": ["sid", "start_date", "end_date"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.promotion_vip_discount(
                    _required_int(args, "sid"),
                    _required_text(args, "start_date"),
                    _required_text(args, "end_date"),
                ),
            ),
            "lingxing_promotion_coupon": ToolDefinition(
                name="lingxing_promotion_coupon",
                description="拉取优惠券活动列表，并补充 coupon.amount_off / coupon.percent_off 标签。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "sid": {"type": "integer"},
                        "start_date": {"type": "string"},
                        "end_date": {"type": "string"},
                    },
                    "required": ["sid", "start_date", "end_date"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.promotion_coupon(
                    _required_int(args, "sid"),
                    _required_text(args, "start_date"),
                    _required_text(args, "end_date"),
                ),
            ),
            "lingxing_resolve_daily_promotions": ToolDefinition(
                name="lingxing_resolve_daily_promotions",
                description="输入 sid + target_date，汇总 listing 和各促销详情，输出 ASIN 当天命中的统一促销标签。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "sid": {"type": "integer"},
                        "target_date": {"type": "string"},
                        "lookback_days": {"type": "integer"},
                    },
                    "required": ["sid", "target_date"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.resolve_daily_promotions(
                    _required_int(args, "sid"),
                    _required_text(args, "target_date"),
                    lookback_days=_optional_int(args, "lookback_days") or 90,
                ),
            ),
            "lingxing_asin_product_snapshot": ToolDefinition(
                name="lingxing_asin_product_snapshot",
                description=(
                    "按店铺 sid 查询 1 到 50 个 ASIN 的产品快照，返回产品名、采购成本、前台售价、"
                    "FBA 实时库存、产品表现销量 volume 和产品链接。单个 ASIN 也使用 asins 数组传入，"
                    "例如 [\"B0...\"]；超过 50 个时客户端 Agent 应自行按 50 个一批拆分并串行调用。"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "sid": {"type": "integer", "description": "领星店铺 sid。"},
                        "asins": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "ASIN 列表，支持 1 到 50 个；单个 ASIN 也传数组，超过 50 个请客户端按批次串行调用。",
                            "minItems": 1,
                            "maxItems": 50,
                        },
                        "start_date": {"type": "string", "description": "销量统计开始日期，YYYY-MM-DD；不传时默认近 30 天。"},
                        "end_date": {"type": "string", "description": "销量统计结束日期，YYYY-MM-DD；不传时默认昨天。"},
                    },
                    "required": ["sid", "asins"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.asin_product_snapshot(
                    sid=_required_int(args, "sid"),
                    asins=_listify_strings(args.get("asins")),
                    start_date=str(args.get("start_date") or "").strip() or None,
                    end_date=str(args.get("end_date") or "").strip() or None,
                ),
            ),
            "lingxing_product_search": ToolDefinition(
                name="lingxing_product_search",
                description=(
                    "按领星中文品名关键词模糊筛选 ASIN。query 支持用斜杠、空格或逗号分隔多个词，例如 广告机/LED；"
                    "兼容大小写、空格和短修饰词差异。可按国家代码、店铺 SID 或店铺名缩小范围。"
                    "服务端批量读取启用店铺产品目录并完成匹配，只返回相关度最高的候选。"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "minLength": 1, "maxLength": 100, "description": "模糊品名或关键词，例如 广告机/LED。"},
                        "country_codes": {"type": "array", "items": {"type": "string"}, "description": "可选；国家/站点代码，例如 US、DE。"},
                        "sids": {"type": "array", "items": {"type": "integer"}, "description": "可选；领星店铺 SID。"},
                        "store_names": {"type": "array", "items": {"type": "string"}, "description": "可选；店铺名关键词，采用包含匹配。"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20, "description": "最多返回候选数，默认 20。"},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.product_search(
                    query=_required_text(args, "query"),
                    country_codes=_listify_strings(args.get("country_codes")),
                    sids=_list_of_ints(args, "sids"),
                    store_names=_listify_strings(args.get("store_names")),
                    limit=_optional_int(args, "limit") or 20,
                ),
            ),
            "lingxing_local_product_costs": ToolDefinition(
                name="lingxing_local_product_costs",
                description="按本地 SKU 或 SKU 标识查询领星本地产品成本，返回采购价、头程运输成本、采购员和供应商报价。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "sku_list": {"type": "array", "items": {"type": "string"}},
                        "sku_identifier_list": {"type": "array", "items": {"type": "string"}},
                        "update_time_start": {"type": "integer"},
                        "update_time_end": {"type": "integer"},
                        "create_time_start": {"type": "integer"},
                        "create_time_end": {"type": "integer"},
                        "page_size": {"type": "integer"},
                        "include_supplier_quotes": {"type": "boolean"},
                        "include_raw": {"type": "boolean"},
                    },
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.local_product_costs(
                    sku_list=_listify_strings(args.get("sku_list")),
                    sku_identifier_list=_listify_strings(args.get("sku_identifier_list")),
                    update_time_start=_optional_int(args, "update_time_start"),
                    update_time_end=_optional_int(args, "update_time_end"),
                    create_time_start=_optional_int(args, "create_time_start"),
                    create_time_end=_optional_int(args, "create_time_end"),
                    page_size=_optional_int(args, "page_size") or 1000,
                    include_supplier_quotes=_optional_bool(args, "include_supplier_quotes", True),
                    include_raw=_optional_bool(args, "include_raw", False),
                ),
            ),
            "lingxing_smoke_check": ToolDefinition(
                name="lingxing_smoke_check",
                description="按 SellerLists -> StoreSales -> Orderlists -> promotionListingList 做最小烟测。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "sid": {"type": "integer"},
                        "date": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.smoke_check(
                    sid=_optional_int(args, "sid"),
                    site_date=str(args.get("date") or "").strip() or None,
                    allowed_profile_ids=args.get("_allowed_profile_ids"),
                    check_ad_profile=args.get("_check_ad_profile"),
                    bind_ad_profile=args.get("_bind_ad_profile"),
                    capture_ad_profiles=args.get("_capture_ad_profiles"),
                ),
            ),
            "lingxing_ad_accounts": ToolDefinition(
                name="lingxing_ad_accounts",
                description="查询广告账号列表，可按 sid / profile_id / 国家 / 状态过滤。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "type": {"type": "string"},
                        "sid": {"type": "integer"},
                        "profile_id": {"type": "integer"},
                        "country_code": {"type": "string"},
                        "status": {"type": "integer"},
                    },
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.ad_accounts(
                    account_type=str(args.get("type") or "seller").strip() or "seller",
                    sid=_optional_int(args, "sid"),
                    profile_id=_optional_int(args, "profile_id"),
                    country_code=str(args.get("country_code") or "").strip() or None,
                    status=_optional_int(args, "status"),
                ),
            ),
            "lingxing_report_export_create": ToolDefinition(
                name="lingxing_report_export_create",
                description="创建亚马逊报告导出任务。运营和财务成员需使用授权 SID，不得覆盖地区、卖家或站点；后续传回本工具返回的任务标识。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "sid": {"type": "integer"},
                        "report_type": {"type": "string"},
                        "data_start_time": {"type": "string"},
                        "data_end_time": {"type": "string"},
                        "marketplace_ids": {"type": "array", "items": {"type": "string"}},
                        "region": {"type": "string"},
                        "seller_id": {"type": "string"},
                    },
                    "required": ["sid", "report_type"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.report_export_create(
                    sid=_required_int(args, "sid"),
                    report_type=_required_text(args, "report_type"),
                    data_start_time=str(args.get("data_start_time") or "").strip() or None,
                    data_end_time=str(args.get("data_end_time") or "").strip() or None,
                    marketplace_ids=_listify_strings(args.get("marketplace_ids")) or None,
                    region=str(args.get("region") or "").strip() or None,
                    seller_id=str(args.get("seller_id") or "").strip() or None,
                ),
            ),
            "lingxing_report_export_query": ToolDefinition(
                name="lingxing_report_export_query",
                description="查询亚马逊报告导出任务结果。运营和财务成员须传授权 SID 和该成员创建时返回的任务标识。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "sid": {"type": "integer"},
                        "task_id": {"type": "string"},
                        "region": {"type": "string"},
                        "seller_id": {"type": "string"},
                    },
                    "required": ["task_id"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.report_export_query(
                    sid=_optional_int(args, "sid"),
                    task_id=_required_text(args, "task_id"),
                    region=str(args.get("region") or "").strip() or None,
                    seller_id=str(args.get("seller_id") or "").strip() or None,
                ),
            ),
            "lingxing_report_export_refresh_url": ToolDefinition(
                name="lingxing_report_export_refresh_url",
                description="续期亚马逊报告下载链接。运营和财务成员须传授权 SID 和查询结果中的报告文档标识。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "sid": {"type": "integer"},
                        "report_document_id": {"type": "string"},
                        "region": {"type": "string"},
                        "seller_id": {"type": "string"},
                    },
                    "required": ["report_document_id"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.report_export_refresh_url(
                    sid=_optional_int(args, "sid"),
                    report_document_id=_required_text(args, "report_document_id"),
                    region=str(args.get("region") or "").strip() or None,
                    seller_id=str(args.get("seller_id") or "").strip() or None,
                ),
            ),
            "lingxing_report_export_download": ToolDefinition(
                name="lingxing_report_export_download",
                description="下载并解析亚马逊报告导出文件。运营和财务成员须用授权 SID 和任务或文档标识，不接受直接 URL。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "url": {"type": "string"},
                        "sid": {"type": "integer"},
                        "task_id": {"type": "string"},
                        "report_document_id": {"type": "string"},
                        "region": {"type": "string"},
                        "seller_id": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.report_export_download(
                    url=str(args.get("url") or "").strip() or None,
                    sid=_optional_int(args, "sid"),
                    task_id=str(args.get("task_id") or "").strip() or None,
                    report_document_id=str(args.get("report_document_id") or "").strip() or None,
                    region=str(args.get("region") or "").strip() or None,
                    seller_id=str(args.get("seller_id") or "").strip() or None,
                ),
            ),
            "lingxing_asin_ads_daily_rollup": ToolDefinition(
                name="lingxing_asin_ads_daily_rollup",
                description="按 ASIN 汇总每日广告指标，采用 balanced 归因。店铺有多个可用 Profile 时，请指定 profile_id。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "sid": {"type": "integer"},
                        "profile_id": {"type": "integer", "description": "可选广告 Profile ID，受限账号必须与店铺匹配。"},
                        "asin": {"type": "string"},
                        "start_date": {"type": "string"},
                        "end_date": {"type": "string"},
                        "attribution_policy": {"type": "string"},
                    },
                    "required": ["sid", "asin", "start_date", "end_date"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.asin_ads_daily_rollup(
                    _required_int(args, "sid"),
                    _required_text(args, "asin"),
                    _required_text(args, "start_date"),
                    _required_text(args, "end_date"),
                    attribution_policy=str(args.get("attribution_policy") or "balanced").strip() or "balanced",
                    profile_id=_optional_int(args, "profile_id"),
                ),
            ),
            "lingxing_asin_weekly_rollup": ToolDefinition(
                name="lingxing_asin_weekly_rollup",
                description="按周汇总 ASIN 的总销量、广告指标和促销标签。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "sid": {"type": "integer"},
                        "profile_id": {"type": "integer", "description": "可选广告 Profile ID，受限账号必须与店铺匹配。"},
                        "asin": {"type": "string"},
                        "start_date": {"type": "string"},
                        "end_date": {"type": "string"},
                    },
                    "required": ["sid", "asin", "start_date", "end_date"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.service.asin_weekly_rollup(
                    _required_int(args, "sid"),
                    _required_text(args, "asin"),
                    _required_text(args, "start_date"),
                    _required_text(args, "end_date"),
                    profile_id=_optional_int(args, "profile_id"),
                ),
            ),
            "lingxing_ads_operation_logs": ToolDefinition(
                name="lingxing_ads_operation_logs",
                description="查询广告操作日志，支持 SP/SB/SD、ERP/亚马逊后台来源和广告对象类型过滤。",
                input_schema=_operation_logs_schema(),
                handler=lambda args: self.service.ads_operation_logs(
                    sid=_required_int(args, "sid"),
                    log_source=_required_text(args, "log_source"),
                    sponsored_type=_required_text(args, "sponsored_type"),
                    operate_type=_required_text(args, "operate_type"),
                    start_date=_required_text(args, "start_date"),
                    end_date=_required_text(args, "end_date"),
                    offset=_optional_int(args, "offset") or 0,
                    length=_optional_int(args, "length") or 100,
                ),
            ),
        }
        for spec in AD_MANAGEMENT_TOOL_SPECS:
            tools[spec.tool_name] = ToolDefinition(
                name=spec.tool_name,
                description=spec.description,
                input_schema=_ad_management_schema(spec),
                handler=lambda args, tool_spec=spec: self._run_ad_management_tool(tool_spec, args),
            )
        for spec in ALL_ENDPOINT_SPECS:
            tools[spec.tool_name] = ToolDefinition(
                name=spec.tool_name,
                description=spec.description,
                input_schema=spec.input_schema,
                handler=lambda args, tool_name=spec.tool_name: self.service.run_endpoint_spec(tool_name, args),
                rate_limit_endpoints=(spec.endpoint,),
            )
        for tool_name, endpoints in MANUAL_TOOL_RATE_LIMIT_ENDPOINTS.items():
            tool = tools.get(tool_name)
            if tool is not None and not tool.rate_limit_endpoints:
                tool.rate_limit_endpoints = _unique_endpoints(endpoints)
        return tools

    def _tools_for_auth(self, auth_match: AuthMatch | None = None) -> dict[str, ToolDefinition]:
        role = _normalize_role(auth_match.role if auth_match else None) or "minimal"
        allowed_names = self.role_tool_names.get(role)
        if allowed_names is None:
            return {}
        unknown_names = sorted(allowed_names.difference(self.tools))
        if unknown_names:
            sys.stderr.write(f"Ignoring unknown MCP tool names for role {role}: {', '.join(unknown_names)}\n")
        return {name: tool for name, tool in self.tools.items()
                if name in allowed_names and name not in {finance_settlement.TOOL_NAME, finance_orders.TOOL_NAME, fbm_orders.TOOL_NAME}}

    def _fbm_available(self, match: AuthMatch | None) -> bool:
        return (
            self.erp_scope is not None and match is not None and match.mode == "multi"
            and _normalize_role(match.role) == "operations" and match.lingxing_uid is not None
            and fbm_orders.TOOL_NAME in self.role_tool_names.get("operations", ())
        )

    def _call_fbm_orders(self, args: dict[str, Any], match: AuthMatch | None) -> dict[str, Any]:
        if match is None or not self._fbm_available(match):
            raise fbm_orders.denied()

        def get_scope() -> dict[int, str]:
            scope = self.erp_scope
            if scope is None or not self._fbm_available(match):
                raise fbm_orders.denied()
            return scope.amazon_store_scope(match)

        return fbm_orders.AmazonFbmOrders(self.service.client, self.report_access).call(match, args, get_scope)

    def _finance_settlement_allowed(
        self, match: AuthMatch | None, tool_name: str = finance_settlement.TOOL_NAME,
    ) -> set[finance_settlement.StoreKey]:
        if (
            self.finance_settlement_scope is None or match is None or match.mode != "multi"
            or _normalize_role(match.role) != "finance" or match.lingxing_uid is None
            or tool_name not in self.role_tool_names.get("finance", ())
        ):
            return set()
        shops = self.finance_settlement_scope.allowed(match.lingxing_uid)
        if tool_name == finance_settlement.TOOL_NAME:
            return {key for key in shops if key[0] in finance_settlement.PLATFORMS.values()}
        return shops

    def _call_finance_settlement(self, arguments: dict[str, Any], match: AuthMatch | None) -> dict[str, Any]:
        denied = LingxingConfigError("结算利润访问受限。", code="finance_settlement_denied")
        if not self._finance_settlement_allowed(match):
            raise denied
        key, body = finance_settlement.request_scope(arguments)

        def check() -> None:
            if key not in self._finance_settlement_allowed(match):
                raise denied

        check()
        with scoped_erp_error_view(), openapi_request_guard(check), openapi_request_budget(30, cached_token_only=True):
            try:
                result = finance_settlement.query_summary(self.service.client, key, body)
            finally:
                check()
        return result

    def _call_finance_orders(self, args: dict[str, Any], match: AuthMatch | None) -> dict[str, Any]:
        if self.finance_orders is None or match is None:
            raise finance_orders.denied()
        return self.finance_orders.call(match, args)

    def list_tools(self, auth_match: AuthMatch | None = None) -> list[dict[str, Any]]:
        finance_tools = ([self.tools[finance_settlement.TOOL_NAME].as_mcp_tool()]
                         if self._finance_settlement_allowed(auth_match) else [])
        if self.finance_orders is not None and auth_match is not None and self.finance_orders.allowed(auth_match):
            finance_tools.append(self.tools[finance_orders.TOOL_NAME].as_mcp_tool())
        try:
            auth_match = self._resolve_erp_scope(auth_match)
        except LingxingConfigError:
            return finance_tools
        if (
            self.erp_scope is not None and auth_match is not None
            and _normalize_role(auth_match.role) in ERP_SCOPED_ROLES and not auth_match.allowed_sids
        ):
            return finance_tools
        tools = [tool.as_mcp_tool() for tool in self._tools_for_auth(auth_match).values()] + finance_tools
        if self._fbm_available(auth_match) and auth_match is not None and auth_match.allowed_sids:
            tools.append(self.tools[fbm_orders.TOOL_NAME].as_mcp_tool())
        return tools

    def _resolve_erp_scope(self, match: AuthMatch | None) -> AuthMatch | None:
        if self.erp_scope is not None and match is not None and _normalize_role(match.role) in ERP_SCOPED_ROLES:
            return self.erp_scope.resolve(match)
        return match

    def call_tool(self, name: str, arguments: dict[str, Any] | None, auth_match: AuthMatch | None = None) -> dict[str, Any]:
        if name == fbm_orders.TOOL_NAME:
            return self._call_fbm_orders(arguments if arguments is not None else {}, auth_match)
        if name == finance_orders.TOOL_NAME:
            return self._call_finance_orders(arguments if arguments is not None else {}, auth_match)
        if name == finance_settlement.TOOL_NAME:
            return self._call_finance_settlement(arguments if arguments is not None else {}, auth_match)
        auth_match = self._resolve_erp_scope(auth_match)
        tool = self._tools_for_auth(auth_match).get(name)
        if tool is None:
            role = _normalize_role(auth_match.role if auth_match else None) or "minimal"
            raise LingxingConfigError(f"Tool is not available for this role or does not exist: {name} (role={role})")
        scoped_arguments = self._erp_scoped_arguments(name, arguments or {}, auth_match)
        scoped = auth_match is not None and _normalize_role(auth_match.role) in ERP_SCOPED_ROLES
        used_profiles: set[int] = set()
        ad_account_profiles: set[int] = set()
        recheck = self._request_scope_check(name, scoped_arguments, auth_match, used_profiles)
        if recheck is not None and name == "lingxing_smoke_check":
            def check_ad_profile(profile_id: int) -> None:
                latest = recheck()
                if (scoped_arguments["sid"], profile_id) not in (latest.profile_store_pairs or ()):
                    raise LingxingConfigError("广告 Profile 授权已失效", code="erp_scope_changed")

            scoped_arguments["_check_ad_profile"] = check_ad_profile
            scoped_arguments["_bind_ad_profile"] = used_profiles.add
            scoped_arguments["_capture_ad_profiles"] = ad_account_profiles.update
        try:
            with (
                scoped_erp_error_view() if scoped else nullcontext(),
                openapi_request_guard(recheck) if recheck is not None else nullcontext(),
            ):
                result = tool.handler(scoped_arguments)
        except Exception:
            if recheck is not None:
                try:
                    recheck()
                except LingxingConfigError as denied:
                    raise denied from None
            raise
        if recheck is not None:
            auth_match = recheck()
            if name == "lingxing_smoke_check":
                data = result.get("data") or {}
                counts = data.get("sample_counts") or {}
                if "ad_accounts" in counts:
                    sid = scoped_arguments["sid"]
                    counts["ad_accounts"] = sum(
                        store == sid and profile in ad_account_profiles
                        for store, profile in auth_match.profile_store_pairs or ()
                    )
        if (
            auth_match is not None and _normalize_role(auth_match.role) in ERP_SCOPED_ROLES
            and name in REPORT_EXPORT_TOOLS and name != "lingxing_report_export_download"
        ):
            return self.report_access.wrap_result(result, auth_match, _required_int(scoped_arguments, "sid"))
        return self._filter_erp_scoped_result(name, result, auth_match)

    def _request_scope_check(
        self, name: str, arguments: dict[str, Any], member: AuthMatch | None, used_profiles: set[int],
    ) -> Callable[[], AuthMatch] | None:
        scope = self.erp_scope
        if scope is None or member is None or _normalize_role(member.role) not in ERP_SCOPED_ROLES:
            return None
        properties = self.tools[name].input_schema["properties"]
        sid = _optional_int(arguments, "sid") if "sid" in properties else None
        sids = {sid} if sid is not None else set()
        for key in ("sids", "storeId"):
            if key in properties:
                sids.update(arguments.get(key, []))
        profiles: set[int] = set()
        if "profile_id" in properties or name == "lingxing_asin_ads_daily_rollup":
            profile = _optional_int(arguments, "profile_id")
            if profile is not None:
                profiles.add(profile)

        def recheck() -> AuthMatch:
            latest = scope.resolve(member)
            required_profiles = profiles | used_profiles
            if (
                not latest.allowed_sids or not sids.issubset(latest.allowed_sids)
                or not required_profiles.issubset(latest.allowed_profile_ids)
                or (sid is not None and not {(sid, profile) for profile in required_profiles}.issubset(latest.profile_store_pairs or ()))
            ):
                raise LingxingConfigError("ERP 权限在调用期间收窄，已停止请求或返回", code="erp_scope_changed")
            return latest

        return recheck

    def _erp_scoped_arguments(
        self,
        name: str,
        arguments: dict[str, Any],
        auth_match: AuthMatch | None,
    ) -> dict[str, Any]:
        role = _normalize_role(auth_match.role if auth_match else None) or "minimal"
        if role not in ERP_SCOPED_ROLES:
            return arguments
        if auth_match is None or auth_match.lingxing_uid is None:
            raise LingxingConfigError("当前账号未绑定领星 ERP UID")
        allowed_sids = set(auth_match.allowed_sids)
        if not allowed_sids:
            raise LingxingConfigError("当前账号没有可访问的店铺 SID")

        scoped = dict(arguments)
        properties = set((self.tools[name].input_schema.get("properties") or {}).keys())
        sid = None
        if "sid" in properties:
            sid = _optional_int(scoped, "sid")
            if sid is not None and sid not in allowed_sids:
                raise LingxingConfigError(f"当前账号无权访问店铺 SID: {sid}")
            if sid is None and name == "lingxing_smoke_check":
                sid = scoped["sid"] = min(allowed_sids)
        if "sids" in properties:
            requested_sids = set(_list_of_ints(scoped, "sids") or [])
            denied_sids = sorted(requested_sids - allowed_sids)
            if denied_sids:
                raise LingxingConfigError(f"当前账号无权访问店铺 SID: {denied_sids}")
            scoped["sids"] = sorted(requested_sids or allowed_sids)
        if "storeId" in properties:
            requested_sids = set(_list_of_ints(scoped, "storeId") or [])
            denied_sids = sorted(requested_sids - allowed_sids)
            if denied_sids:
                raise LingxingConfigError(f"当前账号无权访问店铺 SID: {denied_sids}")
            scoped["storeId"] = sorted(requested_sids or allowed_sids)

        for key in ("seller_id", "seller_ids", "amazon_seller_ids"):
            if scoped.get(key) not in (None, "", []):
                raise LingxingConfigError(f"当前账号不接受 {key}，请改用已授权的 sid/sids")

        if name in REPORT_EXPORT_TOOLS:
            if sid is None:
                raise LingxingConfigError("报告导出工具必须提供已授权的店铺 SID")
            if any(scoped.get(key) not in (None, "", []) for key in ("region", "marketplace_ids", "url")):
                raise LingxingConfigError("当前账号不接受自定义报告区域、站点或直接下载 URL")
            if name == "lingxing_report_export_download" and not (scoped.get("task_id") or scoped.get("report_document_id")):
                raise LingxingConfigError("报告下载需要网关签发的任务或文档标识")
            for key in ("task_id", "report_document_id"):
                if scoped.get(key) not in (None, ""):
                    scoped[key] = self.report_access.unwrap(scoped[key], key, auth_match, sid)

        profile_id = _optional_int(scoped, "profile_id") if "profile_id" in properties else None
        allowed_profiles = set(auth_match.allowed_profile_ids)
        spec = ENDPOINT_SPECS_BY_NAME.get(name)
        uses_profile = name in {"lingxing_asin_ads_daily_rollup", "lingxing_asin_weekly_rollup"} or (
            "profile_id" in properties and name != "lingxing_ad_accounts"
        )
        pairs = auth_match.profile_store_pairs
        store_profiles = {profile for store, profile in pairs or () if sid == store}
        if uses_profile and spec is not None and spec.profile_type != "seller":
            raise LingxingConfigError("当前权限快照只支持 seller 广告账号")
        if uses_profile and profile_id is None:
            if len(store_profiles) != 1:
                raise LingxingConfigError("无法唯一确定该店铺的已授权广告 Profile ID")
            profile_id = scoped["profile_id"] = next(iter(store_profiles))
        if profile_id is not None and profile_id not in allowed_profiles:
            raise LingxingConfigError(f"当前账号无权访问广告 Profile ID: {profile_id}")
        if profile_id is not None and sid is not None and pairs is not None and profile_id not in store_profiles:
            raise LingxingConfigError("该广告 Profile ID 不属于指定店铺")
        if name == "lingxing_smoke_check":
            scoped["_allowed_profile_ids"] = store_profiles if pairs is not None else allowed_profiles
        if name not in STORE_SCOPE_EXCEPTIONS and sid is None and profile_id is None and not (
            {"sids", "storeId"} & properties
        ):
            raise LingxingConfigError("该工具无法验证当前账号的店铺范围")
        return scoped

    def _filter_erp_scoped_result(
        self,
        name: str,
        result: dict[str, Any],
        auth_match: AuthMatch | None,
    ) -> dict[str, Any]:
        role = _normalize_role(auth_match.role if auth_match else None) or "minimal"
        if role not in ERP_SCOPED_ROLES:
            return result
        allowed_sids = set(auth_match.allowed_sids if auth_match else ())
        if name == "lingxing_return_analysis":
            returned_sids: set[int] = set()

            def collect_sids(value: Any) -> None:
                if isinstance(value, dict):
                    for key, item in value.items():
                        if key == "sid" and item not in (None, ""):
                            try:
                                returned_sids.add(int(item))
                            except (TypeError, ValueError) as exc:
                                raise LingxingConfigError("退货分析返回了无法验证的店铺 SID") from exc
                        else:
                            collect_sids(item)
                elif isinstance(value, list):
                    for item in value:
                        collect_sids(item)

            collect_sids(result.get("data"))
            denied_sids = sorted(returned_sids - allowed_sids)
            if denied_sids:
                raise LingxingConfigError(f"退货分析返回了未授权店铺 SID: {denied_sids}")
            return result
        if name not in {"lingxing_seller_lists", "lingxing_ad_accounts"}:
            return result
        allowed_profiles = set(auth_match.allowed_profile_ids if auth_match else ())
        pairs = auth_match.profile_store_pairs if auth_match else None
        data = result.get("data")
        if not isinstance(data, list):
            return result
        filtered = []
        for row in data:
            if not isinstance(row, dict):
                continue
            sid = int(row.get("sid") or 0)
            if sid not in allowed_sids:
                continue
            if name == "lingxing_ad_accounts":
                profile_id = int(row.get("profile_id") or 0)
                if profile_id not in allowed_profiles or (pairs is not None and (sid, profile_id) not in pairs):
                    continue
            filtered.append(row)
        scoped_result = dict(result)
        scoped_result["data"] = filtered
        meta = dict(result.get("meta") or {})
        meta["scope_filtered"] = True
        meta["lingxing_uid"] = auth_match.lingxing_uid if auth_match else None
        scoped_result["meta"] = meta
        return scoped_result

    def rate_limit_policy(self, tool_name: str | None = None) -> dict[str, Any]:
        selected_tools: dict[str, ToolDefinition]
        if tool_name:
            tool = self.tools.get(tool_name)
            if tool is None:
                raise LingxingConfigError(f"?? MCP ??: {tool_name}")
            selected_tools = {tool_name: tool}
        else:
            selected_tools = self.tools

        tool_policies: list[dict[str, Any]] = []
        for name in sorted(selected_tools):
            tool = selected_tools[name]
            endpoints = _unique_endpoints(tool.rate_limit_endpoints)
            endpoint_policies = [rate_limit_policy_for_endpoint(endpoint) for endpoint in endpoints]
            if endpoint_policies:
                client_guidance = (
                    endpoint_policies[0]["client_guidance"]
                    if len(endpoint_policies) == 1
                    else "聚合工具会串行触发多个 endpoint；客户端应按 endpoint 维度排队，避免同类查询并发。"
                )
            else:
                client_guidance = "本工具不直接调用领星业务 OpenAPI；可低风险调用，但不应在业务查询循环中高频轮询。"
            tool_policies.append(
                {
                    "tool_name": name,
                    "description": tool.description,
                    "rate_limit_description": _rate_limit_description(endpoints),
                    "endpoints": endpoints,
                    "endpoint_policies": endpoint_policies,
                    "client_guidance": client_guidance,
                }
            )

        return {
            "ok": True,
            "data": {
                "scope": "all_registered_tools" if tool_name is None else "single_tool",
                "tool_count": len(tool_policies),
                "runtime_settings": rate_limit_runtime_settings(),
                "client_rules": [
                    "调用任意业务工具前先读取 tools/list 的限流说明；复杂任务可先调用 lingxing_rate_limit_policy 获取机器可读策略。",
                    "按 endpoint 分组限流，不按工具名分组；多个工具可能共享同一个领星 endpoint。",
                    "capacity=1 的 endpoint 必须串行调用，默认 1 秒 1 次，不要并发。",
                    "聚合工具由服务端串行调用内部 endpoint；客户端不要把同一聚合查询拆成并发子调用。",
                    "收到 local_rate_limit_timeout 时缩小查询范围或降低并发，而不是立即重试。",
                ],
                "tools": tool_policies,
            },
            "meta": {
                "endpoint": "local_rate_limit_policy",
                "page_count": 1,
                "request_ts": _now_text(),
                "sid": None,
                "date_range": None,
            },
            "warnings": [],
        }

    def initialize_result(self) -> dict[str, Any]:
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {
                "tools": {"listChanged": False},
            },
            "serverInfo": {
                "name": SERVER_NAME,
                "version": SERVER_VERSION,
            },
        }

    def _tool_result(self, payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
        text_payload = payload
        data = payload.get("data")
        if (payload.get("meta") or {}).get("response_mode") == "full" and isinstance(data, dict):
            text_payload = {
                **payload,
                "data": {
                    key: value
                    for key, value in data.items()
                    if key != "records"
                },
            }
            text_payload["data"]["records_omitted_from_text"] = True
        return {
            "content": [{"type": "text", "text": _json_text(text_payload)}],
            "structuredContent": payload,
            "isError": is_error,
        }

    def _tool_error_payload(self, exc: Exception, *, scoped: bool = False) -> dict[str, Any]:
        error = public_erp_error(exc, scoped=scoped)
        endpoint = (exc.endpoint or "unknown") if not scoped and isinstance(exc, LingxingClientError) else "unknown"
        return {
            "ok": False,
            "error": error,
            "meta": {
                "endpoint": endpoint,
                "page_count": 0,
                "request_ts": _now_text(),
                "sid": None,
                "date_range": None,
            },
            "warnings": [error["message"] if scoped else str(exc)],
        }

    def _jsonrpc_result(self, request_id: Any, result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _jsonrpc_error(self, request_id: Any, code: int, message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": code, "message": message}
        if data:
            payload["data"] = data
        return {"jsonrpc": "2.0", "id": request_id, "error": payload}

    def dispatch(self, request: dict[str, Any], auth_match: AuthMatch | None = None) -> dict[str, Any] | None:
        method = request.get("method")
        request_id = request.get("id")
        params = request.get("params") or {}

        if method == "notifications/initialized":
            return None
        if method == "initialize":
            return self._jsonrpc_result(request_id, self.initialize_result())
        if method == "ping":
            return self._jsonrpc_result(request_id, {})
        if method == "tools/list":
            return self._jsonrpc_result(request_id, {"tools": self.list_tools(auth_match)})
        if method == "resources/list":
            return self._jsonrpc_result(request_id, {"resources": []})
        if method == "prompts/list":
            return self._jsonrpc_result(request_id, {"prompts": []})
        if method == "tools/call":
            try:
                name = str(params.get("name") or "").strip()
                arguments = params.get("arguments") or {}
                result = self.call_tool(name, arguments, auth_match)
                return self._jsonrpc_result(request_id, self._tool_result(result))
            except Exception as exc:
                scoped = (isinstance(params, dict) and str(params.get("name") or "").strip()
                          in {finance_settlement.TOOL_NAME, finance_orders.TOOL_NAME, fbm_orders.TOOL_NAME}
                          or auth_match is not None and _normalize_role(auth_match.role) in ERP_SCOPED_ROLES)
                return self._jsonrpc_result(
                    request_id, self._tool_result(self._tool_error_payload(exc, scoped=scoped), is_error=True),
                )
        if request_id is None:
            return None
        return self._jsonrpc_error(request_id, -32601, f"Method not found: {method}")


def _read_stdio_message(stream: Any) -> dict[str, Any] | None:
    headers: dict[str, str] = {}
    while True:
        line = stream.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        key, _, value = line.decode("utf-8").partition(":")
        headers[key.strip().lower()] = value.strip()
    content_length = int(headers.get("content-length", "0"))
    if content_length <= 0:
        return None
    body = stream.read(content_length)
    if not body:
        return None
    return json.loads(body.decode("utf-8"))


def _write_stdio_message(stream: Any, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\nContent-Type: application/json\r\n\r\n".encode("ascii")
    stream.write(header)
    stream.write(body)
    stream.flush()


def run_stdio_server(app: LingxingMCPApplication | None = None) -> int:
    application = app or LingxingMCPApplication()
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while True:
        message = _read_stdio_message(stdin)
        if message is None:
            return 0
        response = application.dispatch(message)
        if response is not None:
            _write_stdio_message(stdout, response)


def process_http_request(
    app: LingxingMCPApplication,
    *,
    auth: BearerAuthConfig,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, Any]]:
    normalized_headers = {str(key).lower(): str(value) for key, value in (headers or {}).items()}
    authorization = normalized_headers.get("authorization", "")

    if method == "GET" and path == "/healthz":
        return HTTPStatus.OK, {
            "ok": True,
            "server": SERVER_NAME,
            "version": SERVER_VERSION,
            "auth": auth.summary(),
        }
    if path != "/mcp":
        return HTTPStatus.NOT_FOUND, {"error": "not_found"}
    if method == "OPTIONS":
        return HTTPStatus.NO_CONTENT, {}
    match = auth.authenticate_header(authorization)
    if match is None:
        return HTTPStatus.UNAUTHORIZED, {
            "error": "missing_or_invalid_bearer",
            "message": "需要 Authorization: Bearer <LINGXING_MCP_BEARER_TOKEN> 或多人令牌文件中的有效成员令牌。",
        }
    if method == "GET":
        return HTTPStatus.OK, {
            "ok": True,
            "protocolVersion": PROTOCOL_VERSION,
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "capabilities": {"tools": {"listChanged": False}},
            "auth": {
                "mode": match.mode,
                "token_id": match.token_id,
                "role": _normalize_role(match.role) or "minimal",
            },
        }
    if method == "POST":
        try:
            request = json.loads((body or b"").decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return HTTPStatus.BAD_REQUEST, {"error": "invalid_json"}
        if not isinstance(request, dict):
            return HTTPStatus.BAD_REQUEST, {"error": "invalid_request"}
        response = app.dispatch(request, auth_match=match)
        if response is None:
            return HTTPStatus.ACCEPTED, {"ok": True}
        return HTTPStatus.OK, response
    return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method_not_allowed"}


def _send_json_response(
    handler: BaseHTTPRequestHandler,
    status: int,
    payload: dict[str, Any],
    *,
    audit_id: str = "",
) -> tuple[int, dict[str, Any], int, bool]:
    actual_status = int(status)
    actual_payload = payload
    try:
        body = json.dumps(actual_payload, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        actual_status = int(HTTPStatus.INTERNAL_SERVER_ERROR)
        actual_payload = {"error": "response_serialization_failed"}
        body = json.dumps(actual_payload).encode("utf-8")
    try:
        handler.send_response(actual_status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        if audit_id:
            handler.send_header("X-Mcp-Audit-Id", audit_id)
        handler._send_cors_headers()  # type: ignore[attr-defined]
        handler.end_headers()
        handler.wfile.write(body)
        return actual_status, actual_payload, len(body), True
    except OSError:
        return actual_status, actual_payload, len(body), False


def _build_http_handler(
    app: LingxingMCPApplication,
    auth: BearerAuthConfig,
    audit_logger: MCPAuditLogger | None = None,
) -> type[BaseHTTPRequestHandler]:
    logger = audit_logger or MCPAuditLogger()

    class Handler(BaseHTTPRequestHandler):
        server_version = "LingxingMCP/1.0"

        def _send_cors_headers(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", CORS_ALLOW_HEADERS)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id, X-Mcp-Audit-Id")

        def _send_json(
            self,
            status: int,
            payload: dict[str, Any],
            *,
            audit_id: str = "",
        ) -> tuple[int, dict[str, Any], int, bool]:
            return _send_json_response(self, status, payload, audit_id=audit_id)

        def do_GET(self) -> None:  # noqa: N802
            if len(self.headers.get_all("Authorization", [])) > 1:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "multiple_authorization_headers"})
                return
            export_headers = self.headers.get_all(finance_orders.DOWNLOAD_HEADER, [])
            if self.path == finance_orders.DOWNLOAD_PATH and export_headers:
                if len(export_headers) != 1:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "multiple_export_job_headers"})
                    return
                self._download_finance_orders(export_headers[0])
                return
            status, payload = process_http_request(
                app,
                auth=auth,
                method="GET",
                path=self.path,
                headers={key: value for key, value in self.headers.items()},
            )
            self._send_json(status, payload)

        def _download_finance_orders(self, job_id: str) -> None:
            started = time.monotonic()
            audit_id = uuid.uuid4().hex[:16]
            match = auth.authenticate_header(self.headers.get("Authorization", ""))
            service = app.finance_orders
            status = HTTPStatus.NOT_FOUND
            delivered = False
            try:
                if match is None:
                    status = HTTPStatus.UNAUTHORIZED
                    self._send_json(status, {"error": "missing_or_invalid_bearer"}, audit_id=audit_id)
                    return
                if service is None:
                    raise finance_orders.denied()
                path = service.download(match, job_id)
                with path.open("rb") as stream:
                    size = os.fstat(stream.fileno()).st_size
                    service.download(match, job_id)
                    status = HTTPStatus.OK
                    self.connection.settimeout(10)
                    self.send_response(status)
                    self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                    self.send_header("Content-Disposition", 'attachment; filename="settlement-order-details.xlsx"')
                    self.send_header("Cache-Control", "private, no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("X-Mcp-Audit-Id", audit_id)
                    self.send_header("Content-Length", str(size))
                    self.end_headers()
                    while chunk := stream.read(256 * 1024):
                        service.download(match, job_id)
                        self.wfile.write(chunk)
                    delivered = True
            except (OSError, LingxingConfigError):
                if status == HTTPStatus.OK:
                    self.close_connection = True
                else:
                    self._send_json(status, {"error": "finance_export_unavailable"}, audit_id=audit_id)
            finally:
                event = {
                    "ts": datetime.now().astimezone().isoformat(), "event": "mcp_audit",
                    "audit_id": audit_id, "token_id": match.token_id if match else None,
                    "tool": finance_orders.TOOL_NAME, "mcp_method": "finance_export_download",
                    "http_status": int(status), "outcome": "ok" if delivered else "not_delivered",
                    "duration_ms": round((time.monotonic() - started) * 1000, 1),
                }
                if not logger.emit(event):
                    report_audit_write_failure(audit_id)

        def do_POST(self) -> None:  # noqa: N802
            started = time.monotonic()
            audit_id = uuid.uuid4().hex[:16]
            headers = {key: value for key, value in self.headers.items()}
            authorization_values = self.headers.get_all("Authorization", [])
            match = auth.authenticate_header(authorization_values[0]) if len(authorization_values) == 1 else None
            body = b""
            status: int = int(HTTPStatus.INTERNAL_SERVER_ERROR)
            payload: dict[str, Any] = {"error": "internal_server_error"}
            response_bytes = 0
            delivered = False
            try:
                if len(authorization_values) > 1:
                    status = int(HTTPStatus.BAD_REQUEST)
                    payload = {"error": "multiple_authorization_headers"}
                else:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length < 0 or length > MAX_HTTP_BODY_BYTES:
                        status = int(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                        payload = {"error": "request_too_large"}
                    else:
                        body = self.rfile.read(length)
                        if len(body) != length:
                            status = int(HTTPStatus.BAD_REQUEST)
                            payload = {"error": "incomplete_request_body"}
                        else:
                            status, payload = process_http_request(
                                app,
                                auth=auth,
                                method="POST",
                                path=self.path,
                                headers=headers,
                                body=body,
                            )
            except ValueError:
                status = int(HTTPStatus.BAD_REQUEST)
                payload = {"error": "invalid_content_length"}
            except (BrokenPipeError, ConnectionResetError):
                payload = {"error": "client_disconnected"}
            except Exception:
                status = int(HTTPStatus.INTERNAL_SERVER_ERROR)
                payload = {"error": "internal_server_error"}

            status, payload, response_bytes, delivered = self._send_json(status, payload, audit_id=audit_id)
            event = build_audit_event(
                audit_id=audit_id,
                auth_match=match,
                body=body,
                status=status,
                payload=payload,
                duration_ms=(time.monotonic() - started) * 1000,
                response_bytes=response_bytes,
                delivered=delivered,
            )
            if should_emit_audit_event(event):
                if not logger.emit(event):
                    report_audit_write_failure(audit_id)

        def do_OPTIONS(self) -> None:  # noqa: N802
            status, _ = process_http_request(
                app,
                auth=auth,
                method="OPTIONS",
                path=self.path,
                headers={key: value for key, value in self.headers.items()},
            )
            self.send_response(status)
            self._send_cors_headers()
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
            return

    return Handler


class _LingxingHTTPServer(ThreadingHTTPServer):
    def __init__(self, host: str, port: int, app: LingxingMCPApplication, auth: BearerAuthConfig, logger: MCPAuditLogger | None):
        self.auth = auth
        self.app = app
        self.erp_scope = app.erp_scope
        super().__init__((host, port), _build_http_handler(app, auth, logger))
        if self.erp_scope is not None:
            self.erp_scope.start()

    def server_close(self) -> None:
        if self.app.finance_orders is not None:
            self.app.finance_orders.close()
        if self.erp_scope is not None:
            self.erp_scope.stop()
        super().server_close()


def create_http_server(
    host: str,
    port: int,
    *,
    bearer_token: str = "",
    tokens_file: str = "",
    app: LingxingMCPApplication | None = None,
    audit_logger: MCPAuditLogger | None = None,
) -> _LingxingHTTPServer:
    application = app or LingxingMCPApplication()
    auth = load_bearer_auth_config(bootstrap_token=bearer_token, tokens_file=tokens_file)
    if application.erp_scope is None:
        members = [
            record for record in auth.records if record.is_active and _normalize_role(record.role) in ERP_SCOPED_ROLES
        ]
        if members:
            uids = {record.lingxing_uid for record in members if record.lingxing_uid is not None}
            application.erp_scope = ERPScopeRefresh.from_env(application.service, uids)
    pins_path = os.getenv("LINGXING_MCP_FINANCE_SETTLEMENT_PINS_FILE", "").strip()
    if (
        application.erp_scope is not None and pins_path
        and os.getenv("LINGXING_MCP_FINANCE_SETTLEMENT_ENABLED") == "1"
        and any(member.is_active and _normalize_role(member.role) == "finance"
                and member.lingxing_uid is not None for member in auth.records)
    ):
        application.finance_settlement_scope = finance_settlement.FinanceSettlementScope(
            application.service.client, Path(pins_path),
        )
        application.erp_scope.finance_settlement = application.finance_settlement_scope
    server = _LingxingHTTPServer(host, port, application, auth, audit_logger)
    spool = os.getenv("LINGXING_MCP_FINANCE_ORDER_DETAILS_SPOOL", "").strip()
    selected_platforms = {part.strip() for part in os.getenv("LINGXING_MCP_FINANCE_ORDER_DETAILS_PLATFORMS", "").split(",") if part.strip()}
    if (
        application.finance_settlement_scope is not None and spool and selected_platforms
        and selected_platforms.issubset(finance_settlement.ORDER_DETAIL_PLATFORMS)
        and os.getenv("LINGXING_MCP_FINANCE_ORDER_DETAILS_ENABLED") == "1"
    ):
        codes = {finance_settlement.ORDER_DETAIL_PLATFORMS[name] for name in selected_platforms}
        try:
            application.finance_orders = finance_orders.FinanceOrderDetails(
                application.service.client,
                lambda member: {key for key in application._finance_settlement_allowed(member, finance_orders.TOOL_NAME)
                                if key[0] in codes},
                Path(spool),
            )
        except OSError:
            sys.stderr.write("finance_order_details_spool_unavailable\n")
    return server


def run_http_server(
    host: str,
    port: int,
    *,
    bearer_token: str = "",
    tokens_file: str = "",
    app: LingxingMCPApplication | None = None,
) -> int:
    server = create_http_server(host, port, bearer_token=bearer_token, tokens_file=tokens_file, app=app)
    print(
        json.dumps(
            {"host": host, "port": port, "mode": "http", "server": SERVER_NAME, "auth": server.auth.summary()},
            ensure_ascii=False,
        )
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def build_http_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="领星 MCP HTTP 服务")
    parser.add_argument("--host", default=os.getenv("LINGXING_MCP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("LINGXING_MCP_PORT", "8099")))
    parser.add_argument("--bearer-token", default=os.getenv("LINGXING_MCP_BEARER_TOKEN", ""))
    parser.add_argument("--tokens-file", default=os.getenv("LINGXING_MCP_TOKENS_FILE", ""))
    return parser
