from __future__ import annotations

import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from lib.lingxing_openapi.audit import build_audit_event
from lib.lingxing_openapi.auth import AuthMatch
from lib.lingxing_openapi.client import LingxingOpenAPIClient, RawResponse
from lib.lingxing_openapi.erp_scope import ERPScopeRefresh
from lib.lingxing_openapi.errors import LingxingConfigError, LingxingRequestError
from lib.lingxing_openapi.finance_settlement import CATALOG_ENDPOINT, PROFIT_ENDPOINT, TOOL_NAME, FinanceSettlementScope
from lib.lingxing_openapi.mcp import LingxingMCPApplication, create_http_server

STORE = "123456789012345678"
SHOP = {"platform_code": 10011, "store_id": STORE, "store_name": "Test Shop", "status": 1, "is_sync": 1}
ARGS = {"platform": "tiktok", "store_id": STORE, "start_date": "2026-11-01", "end_date": "2026-11-30"}
UID = 100
MEMBER = AuthMatch("multi", "finance-test", "", "finance", UID)


def summary():
    return {
        "code": 0,
        "data": {
            "dataList": [{
                "platformCode": "10011", "storeId": int(STORE), "currency": "USD",
                "profitItems": {"salesAmount": Decimal("9.01000000000000001"), "profitMargin": "-0.25%"},
            }],
            "totalCount": 1,
            "total": {"sensitive_total": "STAFF_ONLY"},
        },
    }


class TestFinanceSettlement(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.pins = Path(directory.name) / "shops.json"
        self.tick = 10.0
        self.client = Mock(spec=LingxingOpenAPIClient)
        self.client.app_id = "TEST_APP_ONLY"
        self.service = SimpleNamespace(client=self.client)
        self.finance = self.new_scope()
        self.amazon = ERPScopeRefresh(self.service, {UID}, clock=lambda: self.tick)
        self.app = LingxingMCPApplication(self.service, erp_scope=self.amazon)
        self.app.finance_settlement_scope = self.finance
        self.write_pins()
        self.publish_accounts()
        self.publish_directory()

    def new_scope(self):
        return FinanceSettlementScope(self.client, self.pins, clock=lambda: self.tick)

    def write_pins(self, *, include=True, pin=STORE, tenant=None):
        policy = {
            "tenant_key": tenant or self.finance.tenant_key,
            "version": 1,
            "stores": [{"platform_code": "10011", "store_id": pin, "store_name": "Test Shop"}] if include else [],
        }
        self.pins.write_text(json.dumps(policy))

    def publish_accounts(self, seller="Test Shop", role="财务", status=1):
        self.tick += 1
        self.finance.capture_accounts({"data": [{"uid": UID, "status": status, "role": role, "seller": seller}]}, self.tick)

    def publish_directory(self, *shops):
        self.tick += 1
        rows = list(shops) or [SHOP]
        self.client.post_json.side_effect = None
        self.client.post_json.return_value = {"data": {"list": rows, "total": str(len(rows))}}
        self.assertTrue(self.finance.refresh_directory())
        self.client.post_json.reset_mock()
        self.client.post_json.return_value = summary()

    def tool_names(self, match=MEMBER):
        return {tool["name"] for tool in self.app.list_tools(match)}

    def dispatch(self, arguments=ARGS, match=MEMBER):
        r = self.app.dispatch({"id": 1, "method": "tools/call", "params": {"name": TOOL_NAME, "arguments": arguments}}, match)
        return r["result"]

    def assert_denied(self, match=MEMBER, arguments=ARGS):
        self.assertTrue(self.dispatch(arguments=arguments, match=match)["isError"])
        self.client.post_json.assert_not_called()

    def test_disabled_and_strict_role_allowlist(self):
        self.assertEqual(self.tool_names(), {TOOL_NAME})  # No Amazon SID, but still has multiplatform scope.
        for role in ("operations", "restricted_operations", "custom", "minimal"):
            self.app.role_tool_names[role] = {TOOL_NAME}
            member = AuthMatch("multi", role, "", role, UID)
            self.assertNotIn(TOOL_NAME, self.tool_names(member))
            self.assert_denied(member)
        self.assert_denied(None)
        self.assert_denied(AuthMatch("single", "bootstrap", "", "finance", UID))
        self.app.finance_settlement_scope = None
        self.assertNotIn(TOOL_NAME, self.tool_names())
        self.assert_denied()

    def test_finance_override_can_remove_tool(self):
        self.app.role_tool_names["finance"].remove(TOOL_NAME)
        self.assert_denied()
        self.assertNotIn(TOOL_NAME, self.tool_names())

    def test_exact_scope_and_decimal_projection(self):
        reply = self.dispatch()
        self.assertFalse(reply["isError"])
        path, body = self.client.post_json.call_args.args
        self.assertEqual(path, PROFIT_ENDPOINT)
        self.assertEqual(body["sids"], [STORE])
        self.assertEqual(body["platformCodes"], ["10011"])
        self.assertEqual(body["summaryField"], "2")
        self.assertEqual(body["dateRangeType"], 0)
        self.assertIs(self.client.post_json.call_args.kwargs["parse_float"], Decimal)
        values = reply["structuredContent"]["data"]["items"][0]
        self.assertEqual(values["sales_amount"], "9.01000000000000001")
        self.assertEqual(values["profit_margin_percent"], "-0.25")
        self.assertIsNone(values["profit"])
        self.assertNotIn("STAFF_ONLY", json.dumps(reply))

    def test_invalid_and_unapproved_input_does_not_send(self):
        for args in (
            {**ARGS, "store_id": int(STORE)}, {**ARGS, "store_id": "2"}, {**ARGS, "platform": "shopify"},
            {**ARGS, "start_date": "2026-10-30"}, {**ARGS, "summaryField": "1"}, {**ARGS, "end_date": "2026-02-30"},
        ):
            with self.subTest(args=args):
                self.assert_denied(arguments=args)

    def test_account_and_store_revocations(self):
        for seller, role, status in (("", "财务", 1), ("Test Shop", "财务", 0)):
            self.publish_accounts(seller, role, status)
            self.assert_denied()
        self.assertNotIn(TOOL_NAME, self.tool_names())
        self.publish_accounts(role="Other")
        self.assertIn(TOOL_NAME, self.tool_names())
        self.app.role_tool_names["finance"].remove(TOOL_NAME)
        self.assert_denied()

    def test_catalog_collision_replacement_and_unusable_status(self):
        for shops in (
            (SHOP, {**SHOP, "store_id": "2", "platform_code": 10002}),
            ({**SHOP, "store_id": "2"},),
            ({**SHOP, "is_sync": 0},),
        ):
            self.publish_directory(*shops)
            self.assert_denied()

    def test_failed_refresh_and_expired_sources_deny(self):
        self.client.post_json.return_value = {"data": {"total": 2, "list": [SHOP]}}
        self.assertFalse(self.finance.refresh_directory())
        self.client.post_json.reset_mock()
        self.assert_denied()
        self.publish_directory()
        self.tick += 600
        self.assert_denied()
        self.publish_accounts()
        self.tick += 300
        self.assert_denied()

    def test_failed_shared_account_refresh_only_invalidates_finance_pilot(self):
        self.amazon.finance_settlement = self.finance
        self.amazon._snapshot = (self.tick, {UID: (9,)})
        self.client.get_json.side_effect = LingxingRequestError("untrusted upstream details")
        self.assertFalse(self.amazon.refresh())
        self.assert_denied()
        self.assertEqual(self.amazon.resolve(MEMBER).allowed_sids, (9,))

    def test_wrong_tenant_and_missing_pins_are_denied_even_after_restart(self):
        self.assertIn(TOOL_NAME, self.tool_names())
        self.write_pins(tenant="OTHER_TENANT")
        self.assert_denied()
        self.pins.unlink()
        new_scope = self.new_scope()
        new_scope.accounts, new_scope.directory = self.finance.accounts, self.finance.directory
        self.app.finance_settlement_scope = new_scope
        self.assert_denied()
        self.write_pins()
        self.assertIn(TOOL_NAME, self.tool_names())

    def test_revocation_during_rate_limit_or_response(self):
        real = LingxingOpenAPIClient(app_id="TEST_APP_ONLY", app_secret="TEST_SECRET_ONLY")
        self.app.service.client = real
        with patch.object(real, "_build_public_query", return_value={"access_token": "TEST_TOKEN_ONLY"}), \
             patch.object(real, "_apply_rate_limit", side_effect=lambda _: self.finance.invalidate_accounts()), \
             patch("lib.lingxing_openapi.client.urllib.request.urlopen") as send:
            self.assertTrue(self.dispatch()["isError"])
            send.assert_not_called()

        self.publish_accounts()
        self.app.service.client = self.client
        def revoke_after_send(*args, **kwargs):
            self.finance.invalidate_accounts()
            return summary()
        self.client.post_json.side_effect = revoke_after_send
        response = self.dispatch()
        self.assertTrue(response["isError"])
        self.assertNotIn("STAFF_ONLY", json.dumps(response))
        self.assertNotIn("9.010000", json.dumps(response))

    def test_partial_wrong_identity_and_untrusted_errors_never_return_records(self):
        for alteration in ("different_shop", "duplicate", "partial", "missing_count", "percentage"):
            payload = summary()
            data = payload["data"]
            if alteration == "different_shop":
                data["dataList"][0]["storeId"] = "999"
            elif alteration == "duplicate":
                data["dataList"].append(data["dataList"][0])
                data["totalCount"] = 2
            elif alteration == "partial":
                data["totalCount"] = 2
            elif alteration == "missing_count":
                data["totalCount"] = None
            else:
                data["dataList"][0]["profitItems"]["profitMargin"] = Decimal("12.5")
            self.client.post_json.return_value = payload
            result = self.dispatch()
            self.assertTrue(result["isError"], alteration)
            self.assertNotIn("STAFF_ONLY", json.dumps(result))
            self.assertNotIn("9.010000", json.dumps(result))
        for empty in ({"dataList": [], "totalCount": 0}, {"dataList": [], "totalCount": None}, {"dataList": []}):
            self.client.post_json.return_value = {"data": empty}
            self.assertEqual(self.dispatch()["structuredContent"]["data"]["items"], [])
        self.client.post_json.side_effect = LingxingRequestError("STAFF_ONLY")
        self.assertNotIn("STAFF_ONLY", json.dumps(self.dispatch()))

    def test_client_preserves_decimal_only_for_opt_in_and_audit_omits_inputs(self):
        real = LingxingOpenAPIClient(app_id="TEST_APP_ONLY", app_secret="TEST_SECRET_ONLY")
        resp = RawResponse(b'{"code":0,"data":{"value":0.123456789012345678901}}', {}, "test")
        with patch.object(real, "_request_bytes", return_value=resp), patch.object(real, "_apply_rate_limit"), \
             patch.object(real, "_build_public_query", side_effect=lambda _: {"access_token": "TEST_TOKEN_ONLY"}):
            self.assertEqual(real.post_json(PROFIT_ENDPOINT, parse_float=Decimal)["data"]["value"], Decimal("0.123456789012345678901"))
            self.assertIsInstance(real.post_json(CATALOG_ENDPOINT)["data"]["value"], float)
        body = json.dumps({"method": "tools/call", "params": {"name": f" {TOOL_NAME} ", "arguments": {"STAFF_ONLY": STORE}}}).encode()
        event = build_audit_event(audit_id="TEST", auth_match=MEMBER, body=body, status=200, payload={"result": self.dispatch()},
                                  duration_ms=1, response_bytes=200, delivered=True)
        self.assertEqual(event["tool"], TOOL_NAME)
        for text in ("STAFF_ONLY", STORE, "9.010000", "arguments", "request_bytes", "response_bytes", "role"):
            self.assertNotIn(text, json.dumps(event))

    def test_http_activation_changes_only_eligible_finance_tool_list(self):
        tokens = self.pins.with_name("tokens.json")
        tokens.write_text(json.dumps({"tokens": [
            {"id": role, "token": f"TEST-{role}", "status": "active", "role": role, "lingxing_uid": UID}
            for role in ("finance", "operations")
        ]}))
        self.write_pins()
        for enabled in (False, True):
            with self.subTest(enabled=enabled), patch.dict(os.environ, {
                "LINGXING_MCP_FINANCE_SETTLEMENT_ENABLED": str(int(enabled)),
                "LINGXING_MCP_FINANCE_SETTLEMENT_PINS_FILE": str(self.pins),
            }), patch.object(ERPScopeRefresh, "start"):
                app = LingxingMCPApplication(self.service)
                with create_http_server("127.0.0.1", 0, tokens_file=str(tokens), app=app) as server:
                    now = time.monotonic()
                    app.erp_scope._snapshot = (now, {UID: (9,)})
                    if enabled:
                        scope = app.finance_settlement_scope
                        scope.accounts = (now, self.finance.accounts[1])
                        scope.directory = (now, self.finance.directory[1])
                    else:
                        self.assertIsNone(app.finance_settlement_scope)
                    thread = threading.Thread(target=server.serve_forever, daemon=True)
                    thread.start()

                    def rpc(role, method, params=None):
                        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=4)
                        try:
                            conn.request("POST", "/mcp", json.dumps({"id": 1, "method": method, "params": params}),
                                         {"Authorization": f"Bearer TEST-{role}", "Content-Type": "application/json"})
                            response = conn.getresponse()
                            data = json.loads(response.read())
                            self.assertEqual(response.status, 200)
                            return data["result"]
                        finally:
                            conn.close()

                    try:
                        for role, expected in (("finance", 22 + enabled), ("operations", 78)):
                            tools = {tool["name"] for tool in rpc(role, "tools/list")["tools"]}
                            self.assertEqual(len(tools), expected)
                            self.assertEqual(TOOL_NAME in tools, enabled and role == "finance")
                        params = {"name": TOOL_NAME, "arguments": ARGS}
                        self.assertTrue(rpc("operations", "tools/call", params)["isError"])
                        self.assertEqual(rpc("finance", "tools/call", params)["isError"], not enabled)
                        self.assertEqual(self.client.post_json.call_count, int(enabled))
                        if enabled:
                            previous = self.pins.read_bytes()
                            self.pins.unlink()
                            self.assertEqual(len(rpc("finance", "tools/list")["tools"]), 22)
                            self.assertTrue(rpc("finance", "tools/call", params)["isError"])
                            scope.capture_accounts({"data": [{"uid": UID, "status": 1, "seller": "Other Shop"}]}, time.monotonic())
                            self.pins.write_bytes(previous)
                            self.assertTrue(rpc("finance", "tools/call", params)["isError"])
                            self.assertEqual(self.client.post_json.call_count, 1)
                    finally:
                        server.shutdown()
                        thread.join(5)
