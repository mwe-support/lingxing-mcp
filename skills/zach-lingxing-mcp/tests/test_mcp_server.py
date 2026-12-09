from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib.lingxing_openapi.auth import AuthMatch, load_bearer_auth_config  # noqa: E402
from lib.lingxing_openapi.endpoint_specs import ENDPOINT_SPECS_BY_NAME  # noqa: E402
from lib.lingxing_openapi.errors import LingxingConfigError  # noqa: E402
from lib.lingxing_openapi.mcp import (  # noqa: E402
    LingxingMCPApplication,
    REPORT_ACCESS_TOOL_NAMES,
    process_http_request,
)


STDIO_SERVER = ROOT / "mcp-servers" / "lingxing-openapi" / "server.py"


def _read_message(stream) -> dict:
    headers = {}
    while True:
        line = stream.readline()
        if not line:
            raise EOFError("server closed stdout")
        if line in (b"\r\n", b"\n"):
            break
        key, _, value = line.decode("utf-8").partition(":")
        headers[key.strip().lower()] = value.strip()
    length = int(headers.get("content-length", "0"))
    body = stream.read(length)
    return json.loads(body.decode("utf-8"))


def _write_message(stream, payload: dict) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\nContent-Type: application/json\r\n\r\n".encode("ascii")
    stream.write(header)
    stream.write(body)
    stream.flush()


class LingxingMCPTests(unittest.TestCase):
    def test_operations_filters_tools_and_enforces_store_scope(self) -> None:
        app = LingxingMCPApplication()
        match = AuthMatch(
            mode="test",
            token_id="operator-example-a",
            description="Example operator A",
            role="operations",
            lingxing_uid=11,
            allowed_sids=(101, 102),
            allowed_profile_ids=(1001, 1002),
        )
        visible = {tool["name"] for tool in app.list_tools(match)}
        self.assertTrue(REPORT_ACCESS_TOOL_NAMES <= visible)
        self.assertIn("lingxing_fba_shipments", visible)
        self.assertIn("lingxing_product_search", visible)
        self.assertIn("lingxing_order_details", visible)
        self.assertIn("lingxing_local_product_costs", visible)
        self.assertIn("lingxing_return_analysis", visible)

        captured = {}
        app.tools["lingxing_product_search"].handler = lambda args: captured.update(args) or {
            "ok": True,
            "data": [],
            "meta": {},
            "warnings": [],
        }
        app.call_tool("lingxing_product_search", {"query": "广告机"}, match)
        self.assertEqual(captured["sids"], [101, 102])

        with self.assertRaisesRegex(LingxingConfigError, "无权访问店铺 SID"):
            app.call_tool("lingxing_product_search", {"query": "广告机", "sids": [101, 9999]}, match)
        with self.assertRaisesRegex(LingxingConfigError, "无权访问广告 Profile ID"):
            app.call_tool("lingxing_ad_accounts", {"profile_id": 9999}, match)
        with self.assertRaisesRegex(LingxingConfigError, "请改用已授权的 sid/sids"):
            app.call_tool(
                "lingxing_sales_outbound_orders",
                {"start_date": "2026-11-01", "end_date": "2026-11-02", "amazon_seller_ids": ["seller"]},
                match,
            )

        no_scope = AuthMatch(
            mode="test",
            token_id="unbound",
            description="Unbound",
            role="operations",
            lingxing_uid=123,
        )
        with self.assertRaisesRegex(LingxingConfigError, "没有可访问的店铺 SID"):
            app.call_tool("lingxing_product_search", {"query": "广告机"}, no_scope)

        return_args = {}
        app.tools["lingxing_return_analysis"].handler = lambda args: return_args.update(args) or {
            "ok": True,
            "data": [{"infoDTOList": [{"sid": 101}]}],
            "meta": {},
            "warnings": [],
        }
        app.call_tool(
            "lingxing_return_analysis",
            {"startDate": "2026-11-01", "endDate": "2026-11-02", "asinType": "msku", "dateType": 0},
            match,
        )
        self.assertEqual(return_args["storeId"], [101, 102])
        with self.assertRaisesRegex(LingxingConfigError, "无权访问店铺 SID"):
            app.call_tool(
                "lingxing_return_analysis",
                {
                    "startDate": "2026-11-01",
                    "endDate": "2026-11-02",
                    "asinType": "msku",
                    "dateType": 0,
                    "storeId": [101, 9999],
                },
                match,
            )

        app.tools["lingxing_return_analysis"].handler = lambda _: {
            "ok": True,
            "data": [{"infoDTOList": [{"sid": 9999}]}],
            "meta": {},
            "warnings": [],
        }
        with self.assertRaisesRegex(LingxingConfigError, "返回了未授权店铺 SID"):
            app.call_tool(
                "lingxing_return_analysis",
                {"startDate": "2026-11-01", "endDate": "2026-11-02", "asinType": "msku", "dateType": 0},
                match,
            )

    def test_return_analysis_uses_supported_page_size(self) -> None:
        self.assertEqual(ENDPOINT_SPECS_BY_NAME["lingxing_return_analysis"].page_size, 200)

    def test_operations_filters_store_and_ad_account_results(self) -> None:
        app = LingxingMCPApplication()
        match = AuthMatch(
            mode="test",
            token_id="operator-example-b",
            description="Example operator B",
            role="operations",
            lingxing_uid=22,
            allowed_sids=(101,),
            allowed_profile_ids=(1001,),
        )
        app.tools["lingxing_seller_lists"].handler = lambda _: {
            "ok": True,
            "data": [{"sid": 101}, {"sid": 102}],
            "meta": {},
            "warnings": [],
        }
        sellers = app.call_tool("lingxing_seller_lists", {}, match)
        self.assertEqual(sellers["data"], [{"sid": 101}])
        self.assertTrue(sellers["meta"]["scope_filtered"])

        app.tools["lingxing_ad_accounts"].handler = lambda _: {
            "ok": True,
            "data": [
                {"sid": 101, "profile_id": 1001},
                {"sid": 101, "profile_id": 1002},
                {"sid": 102, "profile_id": 1001},
            ],
            "meta": {},
            "warnings": [],
        }
        accounts = app.call_tool("lingxing_ad_accounts", {}, match)
        self.assertEqual(accounts["data"], [{"sid": 101, "profile_id": 1001}])

    def test_operations_checks_each_members_scope_and_preserves_shared_order_details(self) -> None:
        app = LingxingMCPApplication()
        self.assertNotIn("restricted_operations", app.role_tool_names)
        current = AuthMatch("multi", "operator-a", "", "operations", 1, (101,))
        legacy = AuthMatch("multi", "operator-b", "", "restricted_operations", 2, (102,))
        unbound = AuthMatch("multi", "operator-c", "", "operations", allowed_sids=(101,))
        calls = []
        app.tools["lingxing_product_performance"].handler = lambda args: calls.append(args["sid"]) or {"data": []}
        app.tools["lingxing_order_details"].handler = lambda _: {"data": []}

        for match, allowed, denied in [(current, 101, 102), (legacy, 102, 101)]:
            app.call_tool("lingxing_product_performance", {"sid": allowed}, match)
            with self.assertRaisesRegex(LingxingConfigError, "无权访问店铺 SID"):
                app.call_tool("lingxing_product_performance", {"sid": denied}, match)
            self.assertEqual(app.call_tool("lingxing_order_details", {"order_id": "fixture"}, match), {"data": []})
        with self.assertRaisesRegex(LingxingConfigError, "未绑定领星 ERP UID"):
            app.call_tool("lingxing_product_performance", {"sid": 101}, unbound)
        self.assertEqual(calls, [101, 102])

    def test_finance_checks_stores_before_dispatch_and_filters_catalog(self) -> None:
        app = LingxingMCPApplication()
        finance = AuthMatch("multi", "finance-a", "", "finance", 1, (101,))
        unbound = AuthMatch("multi", "finance-b", "", "finance")
        profit = Mock(return_value={"data": []})
        app.tools["lingxing_profit_asin"].handler = profit
        app.tools["lingxing_profit_report_order_list"].handler = profit
        app.tools["lingxing_seller_lists"].handler = lambda _: {"data": [{"sid": 101}, {"sid": 102}]}

        app.call_tool("lingxing_profit_asin", {"sid": 101}, finance)
        app.call_tool("lingxing_profit_report_order_list", {}, finance)
        self.assertEqual(profit.call_args_list[1].args[0]["sids"], [101])
        self.assertEqual(app.call_tool("lingxing_seller_lists", {}, finance)["data"], [{"sid": 101}])
        with self.assertRaisesRegex(LingxingConfigError, "无权访问店铺 SID"):
            app.call_tool("lingxing_profit_asin", {"sid": 102}, finance)
        with self.assertRaisesRegex(LingxingConfigError, "未绑定领星 ERP UID"):
            app.call_tool("lingxing_profit_asin", {"sid": 101}, unbound)
        self.assertEqual(profit.call_count, 2)

    def test_report_access_is_bound_to_member_and_authorized_store(self) -> None:
        app = LingxingMCPApplication()
        ops = AuthMatch("multi", "ops", "", "operations", 1, (101, 102))
        same_uid_other_member = AuthMatch("multi", "other", "", "finance", 1, (101,))
        revoked_sid = AuthMatch("multi", "ops", "", "operations", 1, (102,))
        create = Mock(return_value={"data": {"task_id": "vendor-task"}})
        query = Mock(return_value={"data": {"report_document_id": "vendor-doc", "progress_status": "DONE"}})
        refresh = Mock(return_value={"data": {"report_document_id": "vendor-doc"}})
        download = Mock(return_value={"data": {"parsed_format": "csv", "data": []}})
        for action, handler in (("create", create), ("query", query), ("refresh_url", refresh), ("download", download)):
            app.tools["lingxing_report_export_" + action].handler = handler

        for member in (ops, same_uid_other_member):
            with self.subTest(role=member.role):
                store = {"sid": 101}
                task = app.call_tool("lingxing_report_export_create", {**store, "report_type": "fixture"}, member)["data"]["task_id"]
                self.assertNotEqual(task, "vendor-task")
                document = app.call_tool("lingxing_report_export_query", {**store, "task_id": task}, member)["data"]["report_document_id"]
                self.assertNotEqual(document, "vendor-doc")
                self.assertEqual(query.call_args.args[0]["task_id"], "vendor-task")
                app.call_tool("lingxing_report_export_refresh_url", {**store, "report_document_id": document}, member)
                self.assertEqual(refresh.call_args.args[0]["report_document_id"], "vendor-doc")
                app.call_tool("lingxing_report_export_download", {**store, "report_document_id": document}, member)
                self.assertEqual(download.call_args.args[0]["report_document_id"], "vendor-doc")
                if member is ops:
                    scoped_task, scoped_doc = task, document

        for name, args, member in (
            ("create", {"sid": 101, "marketplace_ids": ["other"]}, ops),
            ("create", {"sid": 101, "region": "eu"}, ops),
            ("create", {"sid": 101, "seller_id": "other"}, ops),
            ("query", {"sid": 101, "task_id": "vendor-task"}, ops),
            ("query", {"sid": 101, "task_id": scoped_task[:-1]}, ops),
            ("query", {"sid": 101, "task_id": scoped_task}, same_uid_other_member),
            ("query", {"sid": 102, "task_id": scoped_task}, ops),
            ("query", {"sid": 101, "task_id": scoped_task}, revoked_sid),
            ("refresh_url", {"sid": 101, "report_document_id": scoped_task}, ops),
            ("download", {"sid": 101, "report_document_id": scoped_doc, "url": "https://example.invalid"}, ops),
            ("download", {"report_document_id": scoped_doc}, ops),
        ):
            with self.subTest(name=name), self.assertRaises(LingxingConfigError):
                app.call_tool("lingxing_report_export_" + name, args, member)
        self.assertEqual([h.call_count for h in (create, query, refresh, download)], [2, 2, 2, 2])

    def test_implicit_ad_profile_is_checked_before_handler(self) -> None:
        app = LingxingMCPApplication()
        match = AuthMatch("multi", "ops", "", "operations", 1, (101, 102), (1001, 1002),
                          profile_store_pairs=((101, 1001), (101, 1002)))
        service_lookup = Mock(side_effect=AssertionError("unexpected advertising catalog lookup"))
        app.service.ad_accounts = service_lookup
        handler = Mock(return_value={"data": []})
        for name in ("lingxing_ads_sp_campaigns", "lingxing_asin_ads_daily_rollup", "lingxing_ads_update_sp_campaign"):
            app.tools[name].handler = handler
            with self.assertRaisesRegex(LingxingConfigError, "无法唯一确定"):
                app.call_tool(name, {"sid": 101}, match)
        handler.assert_not_called()
        match = AuthMatch("multi", "ops", "", "operations", 1, (101, 102), (1001, 1002),
                          profile_store_pairs=((101, 1001), (102, 1002)))
        with self.assertRaisesRegex(LingxingConfigError, "不属于指定店铺"):
            app.call_tool("lingxing_ads_sp_campaigns", {"sid": 101, "profile_id": 1002}, match)
        app.call_tool("lingxing_ads_sp_campaigns", {"sid": 101}, match)
        self.assertEqual(handler.call_args.args[0]["profile_id"], 1001)
        service_lookup.assert_not_called()

    def test_product_search_is_visible_to_minimal_and_operations(self) -> None:
        app = LingxingMCPApplication()
        for role in ("minimal", "operations"):
            tools = app.list_tools(AuthMatch(mode="test", token_id=role, description="test", role=role))
            tool = next(item for item in tools if item["name"] == "lingxing_product_search")
            schema = tool["inputSchema"]
            self.assertEqual(schema["required"], ["query"])
            self.assertEqual(
                set(schema["properties"]),
                {"query", "country_codes", "sids", "store_names", "limit"},
            )
            self.assertEqual(schema["properties"]["limit"]["maximum"], 50)

        finance_tools = app.list_tools(AuthMatch(mode="test", token_id="finance", description="test", role="finance"))
        self.assertNotIn("lingxing_product_search", {tool["name"] for tool in finance_tools})

    def test_full_report_result_does_not_duplicate_records_in_text_content(self) -> None:
        app = LingxingMCPApplication()
        payload = {
            "ok": True,
            "data": {
                "records": [{"secret_marker": "FULL-ROW"}],
                "record_count": 1,
                "returned_count": 1,
                "truncated": False,
            },
            "meta": {"response_mode": "full"},
            "warnings": [],
        }

        result = app._tool_result(payload)

        self.assertNotIn("FULL-ROW", result["content"][0]["text"])
        self.assertTrue(json.loads(result["content"][0]["text"])["data"]["records_omitted_from_text"])
        self.assertEqual(result["structuredContent"]["data"]["records"][0]["secret_marker"], "FULL-ROW")

    def test_finance_and_operations_can_list_full_export_finance_tools(self) -> None:
        app = LingxingMCPApplication()
        expected = {
            "lingxing_shipment_settlement_report",
            "lingxing_sales_outbound_orders",
            "lingxing_profit_report_order_list",
        }
        for role in ("finance", "operations"):
            tools = app.list_tools(AuthMatch(mode="test", token_id=role, description="test", role=role))
            by_name = {tool["name"]: tool for tool in tools}
            self.assertTrue(expected.issubset(by_name), f"{role} missing {sorted(expected - set(by_name))}")
            for tool_name in {"lingxing_shipment_settlement_report", "lingxing_sales_outbound_orders"}:
                schema = by_name[tool_name]["inputSchema"]
                self.assertEqual(schema["required"], ["start_date", "end_date"])
                self.assertIn("sids", schema["properties"])
                self.assertIn("amazon_seller_ids", schema["properties"])
                self.assertEqual(schema["properties"]["response_mode"]["enum"], ["summary", "full"])
                self.assertIn("preview_limit", schema["properties"])
            transaction_schema = by_name["lingxing_profit_report_order_list"]["inputSchema"]
            self.assertEqual(transaction_schema["required"], ["start_date", "end_date"])
            self.assertIn("sids", transaction_schema["properties"])
            self.assertIn("response_mode", transaction_schema["properties"])
            self.assertIn("preview_limit", transaction_schema["properties"])
            self.assertEqual(transaction_schema["properties"]["response_mode"]["enum"], ["summary", "full"])
            self.assertEqual(transaction_schema["properties"]["preview_limit"]["minimum"], 0)
            self.assertEqual(transaction_schema["properties"]["preview_limit"]["maximum"], 100)

    def test_stdio_can_list_tools_and_call_health_check(self) -> None:
        process = subprocess.Popen(
            [sys.executable, str(STDIO_SERVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert process.stdin is not None
        assert process.stdout is not None
        try:
            _write_message(
                process.stdin,
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            )
            init = _read_message(process.stdout)
            self.assertEqual(init["result"]["serverInfo"]["name"], "lingxing-openapi")

            _write_message(process.stdin, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            tools = _read_message(process.stdout)
            tool_names = {item["name"] for item in tools["result"]["tools"]}
            self.assertIn("lingxing_health_check", tool_names)
            self.assertIn("lingxing_amazon_listing", tool_names)

            _write_message(
                process.stdin,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "lingxing_health_check", "arguments": {}},
                },
            )
            health = _read_message(process.stdout)
            structured = health["result"]["structuredContent"]
            self.assertIn("ok", structured)
            self.assertIn("data", structured)
            self.assertIn("meta", structured)
            self.assertIn("warnings", structured)
        finally:
            process.stdin.close()
            process.terminate()
            process.wait(timeout=5)
            if process.stdout is not None:
                process.stdout.close()
            if process.stderr is not None:
                process.stderr.close()

    def test_http_rejects_missing_bearer_and_accepts_authorized_call(self) -> None:
        app = LingxingMCPApplication()
        auth = load_bearer_auth_config(bootstrap_token="unit-test-token")
        status, payload = process_http_request(
            app,
            auth=auth,
            method="GET",
            path="/mcp",
            headers={},
        )
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"], "missing_or_invalid_bearer")

        status, payload = process_http_request(
            app,
            auth=auth,
            method="POST",
            path="/mcp",
            headers={"Authorization": "Bearer unit-test-token"},
            body=json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "lingxing_health_check", "arguments": {}}}
            ).encode("utf-8"),
        )
        self.assertEqual(status, 200)
        structured = payload["result"]["structuredContent"]
        self.assertIn("ok", structured)
        self.assertEqual(structured["meta"]["endpoint"], "/api/auth-server/oauth/access-token")

    def test_http_accepts_member_token_from_tokens_file(self) -> None:
        app = LingxingMCPApplication()
        with tempfile.TemporaryDirectory() as temp_dir:
            tokens_file = Path(temp_dir) / "tokens.json"
            tokens_file.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "tokens": [
                            {"id": "alice", "description": "Alice", "token": "alice-token", "status": "active"},
                            {"id": "bob", "description": "Bob", "token": "bob-token", "status": "revoked"},
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            auth = load_bearer_auth_config(tokens_file=str(tokens_file))
            ok_status, ok_payload = process_http_request(
                app,
                auth=auth,
                method="GET",
                path="/mcp",
                headers={"Authorization": "Bearer alice-token"},
            )
            self.assertEqual(ok_status, 200)
            self.assertEqual(ok_payload["auth"]["token_id"], "alice")

            denied_status, denied_payload = process_http_request(
                app,
                auth=auth,
                method="GET",
                path="/mcp",
                headers={"Authorization": "Bearer bob-token"},
            )
            self.assertEqual(denied_status, 401)
            self.assertEqual(denied_payload["error"], "missing_or_invalid_bearer")


if __name__ == "__main__":
    unittest.main()
