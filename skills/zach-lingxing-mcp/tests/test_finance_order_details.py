from __future__ import annotations

import http.client
import io
import json
import os
import tempfile
import threading
import time
import unittest
import zipfile
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from lib.lingxing_openapi.audit import MCPAuditLogger
from lib.lingxing_openapi.auth import AuthMatch
from lib.lingxing_openapi.client import LingxingOpenAPIClient
from lib.lingxing_openapi.erp_scope import ERPScopeRefresh
from lib.lingxing_openapi.errors import LingxingConfigError, LingxingRequestError
from lib.lingxing_openapi.finance_order_details import TOOL_NAME, FinanceOrderDetails
from lib.lingxing_openapi.finance_settlement import TOOL_NAME as SUMMARY_TOOL, request_scope
from lib.lingxing_openapi.mcp import LingxingMCPApplication, create_http_server
from scripts.prepare_finance_settlement_catalog import merge_catalog

STORE = "110001234567890123"
SHOP = ("10011", STORE)
OWNER = AuthMatch("multi", "finance-owner", "", "finance", 101)
OTHER = AuthMatch("multi", "finance-other", "", "finance", 101)
OPERATIONS = AuthMatch("multi", "operations", "", "operations", 101)
DATES = {"start_date": "2026-11-01", "end_date": "2026-11-30"}
QUERY = {"action": "query", "platform": "tiktok", "store_id": STORE, **DATES}
EXPORT = {"action": "export", "scope": "all_authorized", **DATES}


def row(i: int = 1) -> dict:
    return {
        "platformCode": "10011", "storeId": STORE, "uniqueId": str(i), "platformOrderNo": "000123",
        "orderItemNo": "000567", "settlementTime": "2026-11-02", "transactionType": "退款" if i % 2 == 0 else "销售",
        "platformName": "TikTok", "storeName": "Test Shop", "mskuId": "1234567890123456789",
        "currency": "USD", "localSku": "=FAKEFORMULA()", "buyerAddress": "PRIVATE_ONLY",
        "profitItems": {"salesAmount": Decimal("-0.123456789012345678"), "profit": "1.25", "profitMargin": "12.50%"},
    }


def response(rows: list[dict], count: int | None) -> dict:
    return {"data": {"dataList": rows, "totalCount": count, "total": {"test_secret": "PRIVATE_ONLY"}}}


class FinanceOrderDetailsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)
        self.client = Mock()
        self.scope = {SHOP}
        self.engine = FinanceOrderDetails(self.client, self.allowed, self.path)
        self.addCleanup(self.engine.close)

    def allowed(self, member):
        return set(self.scope) if member.mode == "multi" and member.role == "finance" and member.lingxing_uid == 101 else set()

    def wait_for_terminal(self, member, job_id):
        for _ in range(100):
            status = self.engine.status(member, {"action": "status", "job_id": job_id})
            if status["status"] in {"ready", "failed"}:
                return status
            time.sleep(.01)
        self.fail("export did not finish")

    def test_query_pagination_and_cursor_owner_validation(self):
        self.client.post_json.side_effect = [response([row(1)], 2), response([row(2)], 2)]
        first = self.engine.query(OWNER, {**QUERY, "page_size": 1})
        self.assertEqual(first["items"][0]["platform_order_no"], "000123")
        self.assertEqual(first["items"][0]["order_item_no"], "000567")
        self.assertEqual(first["items"][0]["sales_amount"], "-0.123456789012345678")
        self.assertNotIn("PRIVATE_ONLY", json.dumps(first))
        self.assertNotIn("msku", first["items"][0])
        cursor = {"action": "query", "cursor": first["next_cursor"]}
        with self.assertRaises(LingxingConfigError):
            self.engine.query(OTHER, cursor)
        with self.assertRaises(LingxingConfigError):
            self.engine.query(OWNER, {**cursor, "cursor": cursor["cursor"] + "a"})
        with self.assertRaises(LingxingConfigError):
            self.engine.query(OWNER, {**cursor, "start_date": "2026-01-01"})
        last = self.engine.query(OWNER, cursor)
        self.assertIsNone(last["next_cursor"])
        self.assertEqual(last["items"][0]["transaction_type"], "退款")
        body = self.client.post_json.call_args.args[1]
        self.assertEqual((body["queryMode"], body["summaryField"], body["sids"], body["pageNum"]), (2, "1", [STORE], 2))
        self.scope.clear()
        with self.assertRaises(LingxingConfigError):
            self.engine.query(OWNER, cursor)
        self.assertEqual(self.client.post_json.call_count, 2)

    def test_query_rejects_cross_shop_and_malformed_pages(self):
        cases = [response([dict(row(), storeId="999")], 1), response([row()], None), response([row()], 2)]
        for payload in cases:
            with self.subTest(payload=payload), self.assertRaises(LingxingRequestError):
                self.client.post_json.return_value = payload
                self.engine.query(OWNER, QUERY)
        self.client.post_json.return_value = response([], None)
        self.assertEqual(self.engine.query(OWNER, QUERY)["items"], [])

    def test_ebay_and_aliexpress_use_order_platform_codes_and_store_scope(self):
        for platform, code, currency in (("ebay", "10003", "USD"), ("aliexpress", "10005", "CNY")):
            with self.subTest(platform=platform):
                args = {**QUERY, "platform": platform}
                self.client.post_json.reset_mock()
                with self.assertRaises(LingxingConfigError):
                    self.engine.query(OWNER, args)
                self.client.post_json.assert_not_called()
                with self.assertRaises(LingxingConfigError):
                    request_scope({key: value for key, value in args.items() if key != "action"})
                self.scope.add((code, STORE))
                self.client.post_json.return_value = response([dict(row(), platformCode=code, currency=currency)], 1)
                item = self.engine.query(OWNER, args)["items"][0]
                self.assertEqual((item["platform_code"], item["currency"]), (code, currency))
                sent = self.client.post_json.call_args.args[1]
                self.assertEqual((sent["platformCodes"], sent["sids"], sent["queryMode"]), ([code], [STORE], 2))

    def test_export_new_platforms_separately_in_original_currencies(self):
        shops = [("ebay", "10003", "USD"), ("aliexpress", "10005", "CNY")]
        self.scope.update((code, STORE) for _, code, _ in shops)
        self.client.post_json.side_effect = [
            response([dict(row(), platformCode=code, currency=currency, platformName=name)], 1)
            for name, code, currency in shops
        ]
        job = self.engine.submit(OWNER, {
            **EXPORT, "scope": "stores", "stores": [{"platform": name, "store_id": STORE} for name, _, _ in shops],
        })
        status = self.wait_for_terminal(OWNER, job["job_id"])
        self.assertEqual((status["status"], status["row_count"], status["platforms"]), ("ready", 2, ["aliexpress", "ebay"]))
        self.assertEqual([sent.args[1]["platformCodes"] for sent in self.client.post_json.call_args_list], [["10003"], ["10005"]])
        with zipfile.ZipFile(self.engine.download(OWNER, job["job_id"])) as workbook:
            xml = workbook.read("xl/worksheets/sheet1.xml").decode()
        self.assertIn(">USD</t>", xml)
        self.assertIn(">CNY</t>", xml)

    def test_catalog_extension_keeps_old_pins_and_rejects_name_transfer(self):
        old = {SHOP: "old"}
        newest = {("10003", "3"): "name 3", ("10005", "5"): "name 5", SHOP: "not allowed to replace old"}
        combined = merge_catalog(old, newest, {"10003", "10005"})
        self.assertEqual(combined, {**old, ("10003", "3"): "name 3", ("10005", "5"): "name 5"})
        with self.assertRaises(ValueError):
            merge_catalog(old, {("10005", "5"): "old"}, {"10005"})
        with self.assertRaises(ValueError):
            merge_catalog(old, newest, {"10011", "10003"})

    def test_query_rechecks_scope_after_response(self):
        def respond(*args, **kwargs):
            self.scope.clear()
            return response([row()], 1)
        self.client.post_json.side_effect = respond
        with self.assertRaises(LingxingConfigError):
            self.engine.query(OWNER, QUERY)

    def test_query_rechecks_after_rate_limit_before_network(self):
        real = LingxingOpenAPIClient(app_id="TEST_APP_ONLY", app_secret="TEST_SECRET_ONLY")
        self.engine.client = real
        with patch.object(real, "_build_public_query", return_value={"access_token": "TEST_TOKEN_ONLY"}), \
             patch.object(real, "_apply_rate_limit", side_effect=lambda _: self.scope.clear()), \
             patch("lib.lingxing_openapi.client.urllib.request.urlopen") as send:
            with self.assertRaises(LingxingConfigError):
                self.engine.query(OWNER, QUERY)
            send.assert_not_called()

    def test_export_has_stable_columns_and_preserves_order_and_amount_precision(self):
        self.client.post_json.return_value = response([row(1), row(2)], 2)
        job = self.engine.submit(OWNER, EXPORT)
        status = self.wait_for_terminal(OWNER, job["job_id"])
        self.assertEqual((status["status"], status["row_count"]), ("ready", 2))
        with self.assertRaises(LingxingConfigError):
            self.engine.download(OTHER, job["job_id"])
        self.assertEqual((status["download_path"], status["download_job_header"]), ("/mcp", "X-Mcp-Export-Job"))
        with zipfile.ZipFile(self.engine.download(OWNER, job["job_id"])) as workbook:
            xml = workbook.read("xl/worksheets/sheet1.xml").decode()
            styles = workbook.read("xl/styles.xml").decode()
        for value in ("000123", "1234567890123456789", "-0.123456789012345678", "退款", "=FAKEFORMULA()"):
            self.assertIn(value, xml)
        for markup in ('ref="A1:AY4"', 'ref="A1:K1"', 'ref="AX1:AY1"', 'r="N3" s="6"><v>0.1250</v>'):
            self.assertIn(markup, xml)
        self.assertIn('formatCode="0.00%;-0.00%"', styles)
        self.assertNotIn(">000567</t>", xml)
        self.assertNotIn("<f>", xml)
        self.assertNotIn("PRIVATE_ONLY", xml)
        self.assertEqual(xml.count(">000123</t>"), 2)
        self.scope.clear()
        with self.assertRaises(LingxingConfigError):
            self.engine.download(OWNER, job["job_id"])

    def test_export_rejects_duplicate_or_incomplete_without_artifact(self):
        for repeated in (True, False):
            page = [row(i) for i in range(1, 201)]
            next_row = row(1 if repeated else 201)
            self.client.post_json.side_effect = [response(page, 201), response([next_row], 201 if repeated else 202)]
            job = self.engine.submit(OWNER, EXPORT)
            status = self.wait_for_terminal(OWNER, job["job_id"])
            self.assertEqual((status["status"], status["row_count"]), ("failed", 0))
            self.assertNotIn("download_path", status)
            self.assertFalse(list(self.engine.spool.iterdir()))

    def test_empty_export_has_headers_and_over_limit_has_no_file(self):
        self.client.post_json.return_value = response([], None)
        job = self.engine.submit(OWNER, EXPORT)
        status = self.wait_for_terminal(OWNER, job["job_id"])
        self.assertEqual((status["status"], status["row_count"]), ("ready", 0))
        path = self.engine.download(OWNER, job["job_id"])
        with zipfile.ZipFile(path) as workbook:
            self.assertIn("平台订单", workbook.read("xl/worksheets/sheet1.xml").decode())
        self.client.post_json.return_value = response([row(1), row(2)], 2)
        with patch("lib.lingxing_openapi.finance_order_details.MAX_ROWS", 1):
            job = self.engine.submit(OWNER, EXPORT)
            status = self.wait_for_terminal(OWNER, job["job_id"])
        self.assertEqual((status["status"], status["reason"]), ("failed", "finance_orders_limit"))
        self.assertEqual(list(self.engine.spool.iterdir()), [path])
        with patch("lib.lingxing_openapi.finance_order_details.MAX_SPOOL_BYTES", path.stat().st_size):
            job = self.engine.submit(OWNER, EXPORT)
            status = self.wait_for_terminal(OWNER, job["job_id"])
        self.assertEqual((status["status"], status["reason"]), ("failed", "finance_orders_limit"))
        self.assertEqual(list(self.engine.spool.iterdir()), [path])

    def test_export_partitions_platforms_and_checks_boundary_pages(self):
        self.scope.add(("10008", "123"))
        a = response([row(i) for i in range(1, 201)], 201)
        b = response([row(201)], 201)
        walmart = response([dict(row(), storeId="123", platformCode="10008")], 1)
        self.client.post_json.side_effect = [walmart, a, b, a, b]
        job = self.engine.submit(OWNER, EXPORT)
        status = self.wait_for_terminal(OWNER, job["job_id"])
        self.assertEqual((status["status"], status["row_count"]), ("ready", 202))
        bodies = [c.args[1] for c in self.client.post_json.call_args_list]
        self.assertEqual([x["pageNum"] for x in bodies], [1, 1, 2, 1, 2])
        for body in bodies:
            self.assertEqual(body["sids"], ["123"] if body["platformCodes"] == ["10008"] else [STORE])

    def test_export_rechecks_scope_mid_job_and_disallows_role(self):
        with self.assertRaises(LingxingConfigError):
            self.engine.submit(OPERATIONS, EXPORT)
        def revoke(*args, **kwargs):
            self.scope.clear()
            return response([row()], 1)
        self.client.post_json.side_effect = revoke
        job = self.engine.submit(OWNER, EXPORT)
        deadline = time.monotonic() + 2
        while self.engine.jobs[job["job_id"]].status != "failed" and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(self.engine.jobs[job["job_id"]].status, "failed")
        self.assertFalse(list(self.engine.spool.iterdir()))

    def test_real_http_rejects_other_member_operations_revoked_and_expired_download(self):
        tokens = self.path / "tokens.json"
        members = (OWNER, OTHER, OPERATIONS)
        tokens.write_text(json.dumps({"tokens": [
            {"id": m.token_id, "token": "test-" + m.token_id, "status": "active", "role": m.role,
             "lingxing_uid": m.lingxing_uid} for m in members
        ]}))
        app = LingxingMCPApplication(Mock())
        app.finance_orders = self.engine
        self.client.post_json.return_value = response([row()], 1)
        job = self.engine.submit(OWNER, EXPORT)
        path = self.wait_for_terminal(OWNER, job["job_id"])["download_path"]
        log = io.StringIO()
        with patch.object(ERPScopeRefresh, "start"), create_http_server(
            "127.0.0.1", 0, app=app, tokens_file=str(tokens), audit_logger=MCPAuditLogger(stream=log),
        ) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            def get(member):
                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=4)
                try:
                    headers = {"Authorization": "Bearer test-" + member.token_id} if member else {}
                    headers["X-Mcp-Export-Job"] = job["job_id"]
                    conn.request("GET", path, headers=headers)
                    r = conn.getresponse()
                    return r.status, r.getheader("Cache-Control"), r.read()
                finally:
                    conn.close()
            try:
                http_status, caching, content = get(OWNER)
                self.assertEqual((http_status, caching, content[:2]), (200, "private, no-store", b"PK"))
                self.assertEqual([get(m)[0] for m in (OTHER, OPERATIONS, None)], [404, 404, 401])
                self.scope.clear()
                self.assertEqual(get(OWNER)[0], 404)
                self.scope.add(SHOP)
                self.engine.jobs[job["job_id"]].expires = time.time() - 1
                self.assertEqual(get(OWNER)[0], 404)
            finally:
                server.shutdown()
                thread.join(5)
        for value in (job["job_id"], "test-finance-owner", STORE, "000123"):
            self.assertNotIn(value, log.getvalue())

    def test_disabled_and_activated_platform_allowlist(self):
        app = LingxingMCPApplication(Mock())
        app.finance_settlement_scope = Mock()
        app.finance_settlement_scope.allowed.return_value = {SHOP, ("10008", "8")}
        settings = {
            "LINGXING_MCP_FINANCE_ORDER_DETAILS_ENABLED": "1",
            "LINGXING_MCP_FINANCE_ORDER_DETAILS_SPOOL": str(self.path),
        }
        with patch.dict(os.environ, {**settings, "LINGXING_MCP_FINANCE_ORDER_DETAILS_PLATFORMS": ""}):
            with create_http_server("127.0.0.1", 0, app=app, bearer_token="TEST-BOOTSTRAP"):
                self.assertIsNone(app.finance_orders)
        with patch.dict(os.environ, {**settings, "LINGXING_MCP_FINANCE_ORDER_DETAILS_PLATFORMS": "walmart"}):
            with create_http_server("127.0.0.1", 0, app=app, bearer_token="TEST-BOOTSTRAP"):
                self.assertEqual(app.finance_orders.allowed(OWNER), {("10008", "8")})
                self.assertFalse(app.finance_orders.allowed(OPERATIONS))
                self.assertIn(TOOL_NAME, {t["name"] for t in app.list_tools(OWNER)})
                app.finance_settlement_scope.allowed.return_value = {SHOP}
                self.assertNotIn(TOOL_NAME, {t["name"] for t in app.list_tools(OWNER)})
        app.finance_settlement_scope.allowed.return_value = {("10003", "8"), ("10005", "9")}
        with patch.dict(os.environ, {**settings, "LINGXING_MCP_FINANCE_ORDER_DETAILS_PLATFORMS": "ebay,aliexpress"}):
            with create_http_server("127.0.0.1", 0, app=app, bearer_token="TEST-BOOTSTRAP"):
                tools = {t["name"] for t in app.list_tools(OWNER)}
                self.assertIn(TOOL_NAME, tools)
                self.assertNotIn(SUMMARY_TOOL, tools)
                self.assertEqual(app.finance_orders.allowed(OWNER), {("10003", "8"), ("10005", "9")})
