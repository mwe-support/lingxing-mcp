from __future__ import annotations

import http.client
import io
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib.lingxing_openapi.auth import AuthMatch, AuthTokenRecord, BearerAuthConfig  # noqa: E402
from lib.lingxing_openapi.audit import MCPAuditLogger  # noqa: E402
from lib.lingxing_openapi.client import LingxingOpenAPIClient, PagedRows, rate_limit_rule_for_endpoint  # noqa: E402
from lib.lingxing_openapi.erp_scope import ACCOUNT_LIST, SELLER_LIST, ERPScopeRefresh  # noqa: E402
from lib.lingxing_openapi.errors import LingxingConfigError, LingxingTransportError  # noqa: E402
from lib.lingxing_openapi.mcp import LingxingMCPApplication, create_http_server, process_http_request  # noqa: E402
from lib.lingxing_openapi.services import LingxingOpenAPIService  # noqa: E402


class ERPScopeFixture:
    def __init__(self) -> None:
        self.client = self
        self.accounts = [
            {"uid": 11, "status": 1, "seller": "First Shop, Second Shop"},
            {"uid": 22, "status": "1", "seller": "First Shop; Second Shop"},
        ]
        self.sellers = [{"sid": 101, "name": "First Shop"}, {"sid": 102, "name": "Second Shop"}]
        self.ads = [{"sid": 101, "profile_id": 901, "status": 1}, {"sid": 102, "profile_id": 902, "status": 1}]
        self.calls: list[int] = []
        self.metadata_calls: list[str] = []
        self.account_error = False
        self.ad_error = False

    def get_json(self, path: str) -> dict:
        self.metadata_calls.append(path)
        if path == ACCOUNT_LIST:
            if self.account_error:
                raise RuntimeError("sensitive upstream error")
            return {"data": self.accounts, "total": 0}
        if path == SELLER_LIST:
            return {"data": self.sellers, "total": len(self.sellers)}
        raise AssertionError(path)

    def ad_accounts(self, **kwargs) -> dict:
        self.metadata_calls.append("ads")
        if self.ad_error:
            raise RuntimeError("sensitive ads error")
        return {"ok": True, "data": self.ads}

    def ad_accounts_for_scope(self) -> list[dict]:
        return self.ad_accounts()["data"]

    def seller_lists(self, **kwargs) -> dict:
        return {"data": self.sellers}

    def orders(self, sid, *args, **kwargs) -> dict:
        self.calls.append(sid)
        return {"data": [{"sid": sid}]}

    store_sales = orders


class ERPScopeTests(unittest.TestCase):
    @staticmethod
    def http_auth(role: str, uid: int = 11) -> BearerAuthConfig:
        return BearerAuthConfig(None, None, (AuthTokenRecord(
            "operator-fixture", "fixture-token", "", "active", "", "", role=role, lingxing_uid=uid,
        ),))

    def http_tool_call(self, app, auth, name, arguments, *, expect_error=True):
        status, payload = process_http_request(
            app, auth=auth, method="POST", path="/mcp",
            headers={"Authorization": "Bearer fixture-token", "Content-Type": "application/json"},
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": name, "arguments": arguments}}).encode(),
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["result"]["isError"], expect_error)
        return payload

    def test_business_errors_are_rechecked_before_serializing_http_response(self) -> None:
        detail = "opaque-upstream-fixture-detail"
        for change in ("store", "profile", "expired", "unchanged"):
            with self.subTest(change=change):
                fixture = ERPScopeFixture()
                clock = [0.]
                sync = ERPScopeRefresh(fixture, {11}, clock=lambda: clock[0])
                self.assertTrue(sync.refresh())
                self.assertTrue(sync.refresh_profiles())
                app = LingxingMCPApplication(service=fixture, erp_scope=sync)
                client = LingxingOpenAPIClient(app_id="fixture", app_secret="fixture")
                tool = "lingxing_ads_sp_campaigns" if change == "profile" else "lingxing_order_lists"
                args = {"sid": 101, "profile_id": 901} if change == "profile" else {"sid": 101}
                app.tools[tool].handler = lambda arguments: client.post_json("/fixture/business", arguments)

                def upstream_error(*args, **kwargs):
                    if change == "store":
                        fixture.accounts[0]["seller"] = "Second Shop"
                        self.assertTrue(sync.refresh())
                    elif change == "profile":
                        fixture.ads = fixture.ads[1:]
                        self.assertTrue(sync.refresh_profiles())
                        self.assertEqual(sync.resolve(AuthMatch("multi", "operator-fixture", "", "operations", 11)).allowed_sids,
                                         (101, 102))
                    elif change == "expired":
                        clock[0] = 900.
                    return {"code": 9876, "msg": "fixture failure", "data": {"detail": detail}}

                with patch.object(client, "_apply_rate_limit"), patch.object(
                    client, "_build_public_query", return_value={"access_token": "fixture"},
                ), patch.object(client, "_request", side_effect=upstream_error):
                    payload = self.http_tool_call(app, self.http_auth("operations"), tool, args)
                result = payload["result"]
                if change == "unchanged":
                    self.assertEqual(result["structuredContent"]["error"]["code"], 9876)
                else:
                    expected = "erp_scope_unavailable" if change == "expired" else "erp_scope_changed"
                    self.assertEqual(result["structuredContent"]["error"]["code"], expected)
                self.assertNotIn(detail, json.dumps(payload))
                self.assertNotIn("/fixture/business", json.dumps(payload))

    def test_shared_catalog_failures_never_serialize_raw_upstream_content_for_scoped_members(self) -> None:
        fixture = ERPScopeFixture()
        fixture.accounts[0]["seller"] = "First Shop"
        fixture.accounts[1]["seller"] = "Second Shop"
        sync = ERPScopeRefresh(fixture, {11, 22})
        self.assertTrue(sync.refresh())
        self.assertTrue(sync.refresh_profiles())
        markers = ("opaque-message-fixture", "opaque-row-fixture", "opaque-detail-fixture", "opaque-query-fixture")
        market_path = "/erp/sc/data/seller/allMarketplace"
        cases = (
            ("lingxing_product_search", "/bd/productPerformance/openApi/asinList", {"query": "fixture"}),
            ("lingxing_seller_lists", SELLER_LIST, {}),
            ("lingxing_ad_accounts", "/basicOpen/baseData/account/list", {}),
        )
        for tool, failing_path, params in cases:
            for mode, error_code in (("business", "9876"), ("http", 503), ("unknown_code", "upstream_error")):
                with self.subTest(tool=tool, mode=mode):
                    client = LingxingOpenAPIClient(app_id="fixture", app_secret="fixture", base_url="https://example.invalid")
                    service = LingxingOpenAPIService(client=client)
                    app = LingxingMCPApplication(service=service, erp_scope=sync)

                    def transport(request, *, timeout):
                        path = urlsplit(request.full_url).path
                        if path == failing_path:
                            if tool == "lingxing_product_search":
                                self.assertEqual(json.loads(request.data)["sid"], [101, 102])
                            fields = {
                                "code": markers[2] if mode == "unknown_code" else error_code,
                                "msg": f"{markers[0]} https://example.invalid/report?sig={markers[3]}",
                                "data": [{"sid": 102, "name": markers[1]}],
                                "error_details": [{"detail": markers[2]}],
                            }
                            if mode == "http":
                                raise HTTPError(request.full_url, 503, "fixture", {"Retry-After": "121"},
                                                io.BytesIO(json.dumps(fields).encode()))
                            response_body = fields
                        elif path == SELLER_LIST:
                            response_body = {"code": 0, "data": [{**store, "mid": 1, "status": 1} for store in fixture.sellers]}
                        else:
                            self.assertEqual(path, market_path)
                            response_body = {"code": 0, "data": [{"mid": 1, "code": "US"}]}
                        response = MagicMock()
                        response.__enter__.return_value.read.return_value = json.dumps(response_body).encode()
                        response.__enter__.return_value.info.return_value = {}
                        response.__enter__.return_value.geturl.return_value = request.full_url
                        return response

                    with patch.object(client, "_apply_rate_limit"), patch.object(
                        client, "_build_public_query", side_effect=lambda params: {"access_token": "fixture"},
                    ), patch("lib.lingxing_openapi.client.urllib.request.urlopen", side_effect=transport):
                        for uid in (11, 22):
                            payload = self.http_tool_call(app, self.http_auth("operations", uid), tool, params)
                            result = payload["result"]["structuredContent"]
                            self.assertEqual(result["error"]["code"], error_code)
                            self.assertEqual(result["meta"]["endpoint"], "unknown")
                            self.assertEqual(result["error"].get("details"), {"retry_after_seconds": 121.0} if mode == "http" else None)
                            serialized = json.dumps(payload)
                            for marker in (*markers, "example.invalid", failing_path):
                                self.assertNotIn(marker, serialized)
                    self.assertIsNone(service._product_search_cache)

    def test_revoked_download_error_does_not_serialize_the_signed_url(self) -> None:
        fixture = ERPScopeFixture()
        sync = ERPScopeRefresh(fixture, {11})
        self.assertTrue(sync.refresh())
        app = LingxingMCPApplication(service=fixture, erp_scope=sync)
        auth = self.http_auth("finance")
        member = auth.authenticate_header("Bearer fixture-token")
        self.assertIsNotNone(member)
        handle = app.report_access.wrap_result({"data": {"task_id": "fixture-task"}}, member, 101)["data"]["task_id"]
        client = LingxingOpenAPIClient(app_id="fixture", app_secret="fixture")
        signed_url = "https://example.invalid/fixture-report?fixture_signature=opaque-fixture-signature"
        app.tools["lingxing_report_export_download"].handler = lambda _: client.download_file(signed_url)

        def download_error(request, *, timeout):
            self.assertEqual(request.full_url, signed_url)
            fixture.accounts[0]["seller"] = "Second Shop"
            self.assertTrue(sync.refresh())
            raise HTTPError(signed_url, 403, "fixture failure", {}, io.BytesIO(b""))

        with patch("lib.lingxing_openapi.client.urllib.request.urlopen", side_effect=download_error) as send:
            payload = self.http_tool_call(app, auth, "lingxing_report_export_download", {"sid": 101, "task_id": handle})
        send.assert_called_once()
        self.assertEqual(payload["result"]["structuredContent"]["error"]["code"], "erp_scope_changed")
        self.assertNotIn("fixture-report", json.dumps(payload))
        self.assertNotIn("opaque-fixture-signature", json.dumps(payload))

    def test_smoke_ad_error_is_not_returned_after_profile_revocation_or_expiration(self) -> None:
        for change in ("profile", "expired", "before_response", "unused", "count_contributor", "unchanged"):
            with self.subTest(change=change):
                fixture = ERPScopeFixture()
                if change == "count_contributor":
                    fixture.ads.append({"sid": 101, "profile_id": 903, "status": 1})
                clock = [0.]
                sync = ERPScopeRefresh(fixture, {11}, clock=lambda: clock[0])
                self.assertTrue(sync.refresh())
                self.assertTrue(sync.refresh_profiles())
                service = LingxingOpenAPIService(client=fixture)
                service.seller_lists = Mock(return_value={"data": [{"sid": 101, "mid": 1, "name": "Fixture Store"}]})
                service.marketplaces = Mock(return_value={"data": [{"mid": 1, "code": "US"}]})
                service.store_sales = Mock(return_value={"ok": True, "data": []})
                service.orders = Mock(return_value={"ok": True, "data": []})
                service.promotion_listing = Mock(return_value={"ok": True, "data": []})
                service.ad_accounts = Mock(return_value={"ok": True, "data": fixture.ads})
                app = LingxingMCPApplication(service=service, erp_scope=sync)
                marker = "opaque-ad-diagnostic-fixture"

                def endpoint(name, args):
                    if name == "lingxing_ads_sp_product_ad_report" and change in {"profile", "expired"}:
                        if change == "profile":
                            fixture.ads = fixture.ads[1:]
                            self.assertTrue(sync.refresh_profiles())
                        else:
                            clock[0] = 899.
                            self.assertTrue(sync.refresh())
                            clock[0] = 900.
                        raise LingxingTransportError(marker, code=403)
                    return {"ok": True, "data": [], "meta": {"endpoint": "/fixture"}}

                service.run_endpoint_spec = Mock(side_effect=endpoint)
                original = service.smoke_check

                def smoke_and_refresh(**kwargs):
                    outcome = original(**kwargs)
                    if change in {"before_response", "unused"}:
                        fixture.ads = fixture.ads[1:] if change == "before_response" else fixture.ads[:1]
                        self.assertTrue(sync.refresh_profiles())
                    elif change == "count_contributor":
                        self.assertEqual(outcome["data"]["sample_counts"]["ad_accounts"], 2)
                        fixture.ads = fixture.ads[:2]
                        self.assertTrue(sync.refresh_profiles())
                    return outcome

                service.smoke_check = smoke_and_refresh
                expect_error = change not in {"unchanged", "unused", "count_contributor"}
                payload = self.http_tool_call(
                    app, self.http_auth("operations"), "lingxing_smoke_check", {"sid": 101, "date": "2026-12-08"},
                    expect_error=expect_error,
                )
                content = payload["result"]["structuredContent"]
                if not expect_error:
                    self.assertTrue(content["data"]["store_sales_ok"])
                    self.assertTrue(content["data"]["sp_product_ad_report_ok"])
                    self.assertEqual(content["data"]["sample_counts"]["ad_accounts"], 1)
                else:
                    self.assertEqual(content["error"]["code"], "erp_scope_changed")
                    self.assertNotIn(marker, json.dumps(payload))

    def test_product_cache_projects_only_verified_children_for_each_member(self) -> None:
        fixture = ERPScopeFixture()
        fixture.accounts[0]["seller"] = "First Shop"
        fixture.accounts[1]["seller"] = "Second Shop"
        sync = ERPScopeRefresh(fixture, {11, 22})
        self.assertTrue(sync.refresh())
        service = LingxingOpenAPIService(client=fixture)
        service.seller_lists = Mock(return_value={"data": fixture.sellers})
        page = PagedRows(rows=[
            {
                "sids": [101, 102], "local_name": "unverified summary name", "item_name": "unverified summary title",
                "asins": [{"asin": "FIXTURE-A", "sid": 101}, {"asin": "FIXTURE-B", "sid": 102},
                          {"asin": "UNKNOWN-ASIN-FIXTURE"}, {"asin": "INVALID-ASIN-FIXTURE", "sid": "unknown"}],
                "price_list": [{"local_name": "Display Alpha", "sid": "0101"}, {"local_name": "Display Beta", "sid": 102},
                               {"local_name": "Unknown quote marker"}, {"local_name": "Invalid quote marker", "sid": False}],
            },
            {"sids": [101], "local_name": "unverified conflicting title", "price_list": [{"local_name": "Display Known", "sid": 101}],
             "asins": [{"asin": "FIXTURE-KNOWN", "sid": 101}, {"asin": "CONFLICT-ASIN-FIXTURE", "sid": 102}]},
            {"sids": [101], "local_name": "unverified parent title", "price_list": [{"local_name": "Display Verified", "sid": 101}],
             "asins": [{"asin": "FIXTURE-PARENT", "sid": 101}], "parent_asins": [{"parent_asin": "PARENT-FIXTURE", "sid": 102}]},
            {"local_name": "Display Missing Parent", "asins": [{"asin": "MISSING-PARENT-FIXTURE", "sid": 101}]},
            {"sids": [101, "invalid"], "local_name": "Display Invalid Parent", "asins": [{"asin": "INVALID-PARENT-FIXTURE", "sid": 101}]},
        ], page_count=3, total=5)
        fixture.paged_post_detailed = Mock(return_value=page)
        app = LingxingMCPApplication(service=service, erp_scope=sync)
        alpha = AuthMatch("multi", "alpha-fixture", "", "operations", 11)
        beta = AuthMatch("multi", "beta-fixture", "", "operations", 22)
        alpha_asins = {"FIXTURE-A", "FIXTURE-KNOWN", "FIXTURE-PARENT"}
        for actor, expected in ((alpha, alpha_asins), (beta, {"FIXTURE-B"}), (alpha, alpha_asins)):
            result = app.call_tool("lingxing_product_search", {"query": "Display"}, actor)
            matches = result["data"]["matches"]
            self.assertEqual({asin for row in matches for asin in row["asins"]}, expected)
            self.assertNotIn("catalog_row_count", result["meta"])
            self.assertNotIn("unverified", json.dumps(matches))
            self.assertEqual(result["meta"]["page_count"], 0)
        for phrase in ("Unknown quote marker", "Invalid quote marker", "unverified conflicting title",
                       "unverified summary title", "unverified parent title"):
            self.assertEqual(app.call_tool("lingxing_product_search", {"query": phrase}, alpha)["data"]["matches"], [])
        fixture.paged_post_detailed.assert_called_once()

        def revoke_during_search(**kwargs):
            fixture.accounts[0]["seller"] = "Second Shop"
            self.assertTrue(sync.refresh())
            return {"data": fixture.sellers}

        service.seller_lists.side_effect = revoke_during_search
        with self.assertRaisesRegex(LingxingConfigError, "权限在调用期间收窄"):
            app.call_tool("lingxing_product_search", {"query": "Display"}, alpha)
        fixture.paged_post_detailed.assert_called_once()

    def test_multi_channel_revocation_stops_the_next_derived_request(self) -> None:
        fixture = ERPScopeFixture()
        sync = ERPScopeRefresh(fixture, {11})
        self.assertTrue(sync.refresh())
        client = LingxingOpenAPIClient(app_id="fixture", app_secret="fixture")
        app = LingxingMCPApplication(service=LingxingOpenAPIService(client=client), erp_scope=sync)
        upstream = MagicMock()
        response = upstream.__enter__.return_value
        response.read.return_value = json.dumps({"code": 0, "data": {"total": 1, "records": [
            {"sid": 101, "amazon_order_id": "fixture-order", "seller_fulfillment_order_id": "fixture-seller-order"},
        ]}}).encode()
        response.info.return_value = {}
        response.geturl.return_value = "https://example.invalid/fixtures"

        def finish_wait(endpoint):
            if endpoint.endswith("/productInformation"):
                fixture.accounts[0]["seller"] = "Second Shop"
                self.assertTrue(sync.refresh())

        with patch.object(client, "_apply_rate_limit", side_effect=finish_wait), patch.object(
            client, "_build_public_query", side_effect=lambda params: {"access_token": "fixture"},
        ), patch("lib.lingxing_openapi.client.urllib.request.urlopen", return_value=upstream) as send:
            payload = self.http_tool_call(app, self.http_auth("operations"), "lingxing_multi_channel_orders", {
                "sids": [101], "start_date": "2026-12-08", "end_date": "2026-12-08", "include_product_detail": True,
            })
        send.assert_called_once()
        error = payload["result"]["structuredContent"]["error"]
        self.assertEqual(error.get("code"), "erp_scope_changed", error["message"])
        self.assertNotIn("fixture-order", json.dumps(payload))

    def test_daily_rollup_validates_explicit_profile_and_fails_closed_on_expiry(self) -> None:
        fixture = ERPScopeFixture()
        fixture.ads.append({"sid": 101, "profile_id": 903, "status": 1})
        clock = [0.]
        sync = ERPScopeRefresh(fixture, {11}, clock=lambda: clock[0])
        self.assertTrue(sync.refresh())
        app = LingxingMCPApplication(service=fixture, erp_scope=sync)
        fixture.asin_ads_daily_rollup = Mock(return_value={"data": []})
        member = AuthMatch("multi", "operator-fixture", "", "operations", 11)
        self.assertIn("profile_id", app.tools["lingxing_asin_ads_daily_rollup"].input_schema["properties"])
        name = "lingxing_asin_ads_daily_rollup"
        args = {"sid": 101, "asin": "fixture", "start_date": "2026-12-08", "end_date": "2026-12-08"}
        with self.assertRaisesRegex(LingxingConfigError, "无权访问广告 Profile"):
            app.call_tool(name, {**args, "profile_id": 903}, member)
        self.assertTrue(sync.refresh_profiles())
        app.call_tool(name, {**args, "profile_id": 903}, member)
        self.assertEqual(fixture.asin_ads_daily_rollup.call_args.kwargs["profile_id"], 903)
        with self.assertRaisesRegex(LingxingConfigError, "不属于指定店铺"):
            app.call_tool(name, {**args, "profile_id": 902}, member)
        with self.assertRaisesRegex(LingxingConfigError, "无权访问广告 Profile"):
            app.call_tool(name, {**args, "profile_id": 999}, member)
        with self.assertRaisesRegex(LingxingConfigError, "无法唯一确定"):
            app.call_tool(name, args, member)
        app.call_tool(name, {**args, "sid": 102}, member)
        self.assertEqual(fixture.asin_ads_daily_rollup.call_args.kwargs["profile_id"], 902)
        clock[0] = 899.
        self.assertTrue(sync.refresh())
        clock[0] = 900.
        with self.assertRaisesRegex(LingxingConfigError, "无权访问广告 Profile"):
            app.call_tool(name, {**args, "profile_id": 903}, member)
        self.assertEqual(fixture.asin_ads_daily_rollup.call_count, 2)

    def test_background_refresh_rejects_revoked_store_for_both_roles_without_reconnect(self) -> None:
        fixture = ERPScopeFixture()
        app = LingxingMCPApplication(service=fixture)
        campaign_handler = Mock(return_value={"data": []})
        app.tools["lingxing_ads_sp_campaigns"].handler = campaign_handler
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ", {
                "LINGXING_MCP_ERP_SCOPE_REFRESH_SECONDS": "1",
                "LINGXING_MCP_ERP_AD_ACCOUNTS_REFRESH_SECONDS": "10",
                "LINGXING_MCP_ERP_SCOPE_MAX_AGE_SECONDS": "15",
            },
        ):
            path = Path(tmp) / "tokens.json"
            members = [("operator", "operations", 11), ("accountant", "finance", 22)]
            path.write_text(json.dumps({"version": 1, "tokens": [
                {
                    "id": member, "token": f"test-{member}", "role": role, "lingxing_uid": uid,
                    "allowed_sids": [101, 102, 999], "allowed_profile_ids": [999],
                }
                for member, role, uid in members
            ]}), encoding="utf-8")
            with create_http_server(
                "127.0.0.1", 0, tokens_file=str(path), app=app,
                audit_logger=MCPAuditLogger(stream=io.StringIO()),
            ) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=4)

                def rpc(member, method, params=None):
                    connection.request("POST", "/mcp", json.dumps({
                        "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {},
                    }), {"Authorization": f"Bearer test-{member}", "Content-Type": "application/json"})
                    resp = connection.getresponse()
                    self.assertEqual(resp.status, 200)
                    return json.loads(resp.read())["result"]

                def wait_for_stores(member, expected):
                    until = time.monotonic() + 4
                    while time.monotonic() < until:
                        result = rpc(member, "tools/call", {"name": "lingxing_seller_lists"})
                        if not result["isError"] and [row["sid"] for row in result["structuredContent"]["data"]] == expected:
                            return
                        time.sleep(.05)
                    self.fail(f"Scope was not refreshed: {member}, {expected}")

                def tool_call(member, tool, sid):
                    return rpc(member, "tools/call", {"name": tool, "arguments": {
                        "sid": sid, "start_date": "2026-12-08", "end_date": "2026-12-08",
                    }})

                try:
                    cases = [("operator", "lingxing_order_lists"), ("accountant", "lingxing_store_sales")]
                    for member, tool in cases:
                        wait_for_stores(member, [101, 102])
                        self.assertFalse(tool_call(member, tool, 101)["isError"])
                        self.assertTrue(tool_call(member, tool, 999)["isError"])
                    until = time.monotonic() + 2
                    while time.monotonic() < until:
                        if not tool_call("operator", "lingxing_ads_sp_campaigns", 101)["isError"]:
                            break
                        time.sleep(.05)
                    else:
                        self.fail("Initial Profile mapping was not ready")
                    self.assertEqual(campaign_handler.call_args.args[0]["profile_id"], 901)
                    self.assertCountEqual(fixture.metadata_calls[:3], [ACCOUNT_LIST, SELLER_LIST, "ads"])

                    fixture.accounts = [{**row, "seller": "Second Shop"} for row in fixture.accounts]
                    for member, tool in cases:
                        wait_for_stores(member, [102])
                        before = len(fixture.calls)
                        result = tool_call(member, tool, 101)
                        self.assertTrue(result["isError"])
                        self.assertEqual(result["structuredContent"]["error"]["code"], "scoped_request_invalid")
                        self.assertEqual(len(fixture.calls), before)
                        self.assertFalse(tool_call(member, tool, 102)["isError"])
                    calls = campaign_handler.call_count
                    denied_profile = rpc("operator", "tools/call", {"name": "lingxing_ad_accounts",
                                                                   "arguments": {"profile_id": 901}})
                    self.assertTrue(denied_profile["isError"])
                    self.assertTrue(tool_call("operator", "lingxing_ads_sp_campaigns", 101)["isError"])
                    self.assertEqual(campaign_handler.call_count, calls)
                    self.assertFalse(tool_call("operator", "lingxing_ads_sp_campaigns", 102)["isError"])
                    self.assertEqual(campaign_handler.call_args.args[0]["profile_id"], 902)
                    self.assertEqual(fixture.metadata_calls.count("ads"), 1)
                finally:
                    connection.close()
                    server.shutdown()
                    thread.join(timeout=4)

    def test_latest_scope_denies_ambiguous_stores_disabled_accounts_and_stale_snapshot(self) -> None:
        fixture = ERPScopeFixture()
        clock = [0.]
        sync = ERPScopeRefresh(fixture, {11, 22}, interval=2, ads_interval=3, max_age=5, clock=lambda: clock[0])
        operator = AuthMatch("multi", "operator", "", "operations", 11, (999,), (999,))
        accountant = AuthMatch("multi", "accountant", "", "finance", 22)
        with self.assertRaisesRegex(LingxingConfigError, "尚未刷新"):
            sync.resolve(operator)
        self.assertTrue(sync.refresh())
        self.assertTrue(sync.refresh_profiles())
        self.assertEqual(sync.resolve(operator).allowed_sids, (101, 102))
        self.assertEqual(sync.resolve(operator).allowed_profile_ids, (901, 902))
        app = LingxingMCPApplication(service=fixture, erp_scope=sync)
        for member, tool in ((operator, "lingxing_order_lists"), (accountant, "lingxing_store_sales")):
            self.assertTrue(app.list_tools(member))
            app.call_tool(tool, {"sid": 101, "start_date": "2026-12-08", "end_date": "2026-12-08"}, member)
        self.assertEqual(fixture.metadata_calls, [ACCOUNT_LIST, SELLER_LIST, "ads"])
        fixture.sellers.append({"sid": 103, "name": "first shop"})
        fixture.accounts[1]["status"] = 0
        fixture.ad_error = True
        clock[0] = 1.
        self.assertTrue(sync.refresh())
        self.assertEqual(sync.resolve(operator).profile_store_pairs, ((102, 902),))
        with self.assertLogs("lib.lingxing_openapi.erp_scope", level="WARNING"):
            self.assertFalse(sync.refresh_profiles())
        self.assertEqual(sync.resolve(operator).allowed_sids, (102,))
        self.assertEqual(sync.resolve(operator).allowed_profile_ids, ())
        with self.assertRaisesRegex(LingxingConfigError, "ERP 账号已停用"):
            sync.resolve(accountant)
        self.assertEqual(app.list_tools(accountant), [])
        fixture.account_error = True
        clock[0] = 4.
        with self.assertLogs("lib.lingxing_openapi.erp_scope", level="WARNING") as logs:
            self.assertFalse(sync.refresh())
        self.assertNotIn("sensitive", logs.output[0])
        self.assertEqual(sync.resolve(operator).allowed_sids, (102,))
        clock[0] = 6.
        with self.assertRaisesRegex(LingxingConfigError, "已过期"):
            sync.resolve(operator)
        self.assertEqual(app.list_tools(operator), [])

    def test_read_result_is_discarded_if_scope_shrinks_during_call(self) -> None:
        fixture = ERPScopeFixture()
        sync = ERPScopeRefresh(fixture, {11})
        app = LingxingMCPApplication(service=fixture, erp_scope=sync)
        match = AuthMatch("multi", "operator", "", "operations", 11)
        self.assertTrue(sync.refresh())

        def revoke_during_call(_):
            fixture.accounts[0]["seller"] = "Second Shop"
            self.assertTrue(sync.refresh())
            return {"data": [{"sid": 101}]}

        app.tools["lingxing_order_lists"].handler = revoke_during_call
        with self.assertRaisesRegex(LingxingConfigError, "权限在调用期间收窄"):
            app.call_tool("lingxing_order_lists", {"sid": 101}, match)

    def test_refresh_failure_backs_off_without_increasing_snapshot_lifetime(self) -> None:
        for base in (300, 600):
            with self.subTest(interval=base):
                clock = [0.]
                attempts = []
                sync = ERPScopeRefresh(ERPScopeFixture(), {11}, clock=lambda: clock[0])
                waits = [base, max(base, 1200), 900, base]

                def refresh(*, raise_on_failure):
                    self.assertTrue(raise_on_failure)
                    attempts.append(clock[0])
                    if len(attempts) == 2:
                        clock[0] += base + 120
                        raise LingxingTransportError("fixture", code=429, details={"retry_after_seconds": 1200})
                    if len(attempts) == 3:
                        raise TimeoutError
                    return True

                def wait(delay):
                    self.assertEqual(delay, waits.pop(0))
                    clock[0] += delay

                with patch.object(sync, "_stop") as stop:
                    stop.is_set.side_effect = lambda: not waits
                    stop.wait.side_effect = wait
                    sync._run(refresh, base)
                self.assertEqual(attempts, [0, base, 2 * base + 1320, 2 * base + 2220])

    def test_blocked_ad_refresh_does_not_delay_store_revocation(self) -> None:
        fixture = ERPScopeFixture()
        sync = ERPScopeRefresh(fixture, {11}, interval=.03, ads_interval=.25, max_age=1)
        match = AuthMatch("multi", "operator", "", "operations", 11)
        self.assertTrue(sync.refresh())
        self.assertTrue(sync.refresh_profiles())
        self.assertEqual(sync.resolve(match).allowed_profile_ids, (901, 902))
        entered = threading.Event()
        release = threading.Event()

        def slow_ad():
            entered.set()
            if not release.wait(4):
                raise TimeoutError
            return fixture.ads

        fixture.ad_accounts_for_scope = slow_ad
        sync.start()
        try:
            self.assertTrue(entered.wait(2))
            fixture.accounts[0]["seller"] = "Second Shop"
            deadline = time.monotonic() + .5
            while sync.resolve(match).allowed_sids != (102,) and time.monotonic() < deadline:
                time.sleep(.005)
            self.assertEqual(sync.resolve(match).allowed_sids, (102,))
            self.assertEqual(sync.resolve(match).allowed_profile_ids, (902,))
            self.assertFalse(release.is_set())
        finally:
            sync.stop()
            release.set()
            for worker in sync._workers:
                worker.join(timeout=4)

    def test_revoked_or_expired_scope_stops_post_after_rate_limit_wait(self) -> None:
        for failure in ("revoked", "expired"):
            with self.subTest(failure=failure):
                fixture = ERPScopeFixture()
                clock = [0.]
                sync = ERPScopeRefresh(fixture, {11}, clock=lambda: clock[0])
                self.assertTrue(sync.refresh())
                self.assertTrue(sync.refresh_profiles())
                app = LingxingMCPApplication(service=fixture, erp_scope=sync)
                member = AuthMatch("multi", "operator", "", "operations", 11)
                client = LingxingOpenAPIClient(app_id="dummy", app_secret="dummy")
                app.tools["lingxing_ads_update_sp_campaign"].handler = lambda args: client.post_json("/fixture", args)

                def finish_wait(_):
                    if failure == "expired":
                        clock[0] = 900.
                    else:
                        fixture.accounts[0]["seller"] = "Second Shop"
                        self.assertTrue(sync.refresh())

                with patch.object(client, "_apply_rate_limit", side_effect=finish_wait) as limiter, patch.object(
                    client, "_build_public_query", return_value={"access_token": "fixture"},
                ), patch("lib.lingxing_openapi.client.urllib.request.urlopen") as transport:
                    with self.assertRaises(LingxingConfigError) as cm:
                        app.call_tool("lingxing_ads_update_sp_campaign", {"sid": 101, "profile_id": 901}, member)
                    self.assertEqual(cm.exception.code, "erp_scope_changed" if failure == "revoked" else "erp_scope_unavailable")
                    limiter.assert_called_once()
                    transport.assert_not_called()

    def test_store_refresh_does_not_extend_the_ad_catalog_lifetime(self) -> None:
        clock = [0.]
        sync = ERPScopeRefresh(ERPScopeFixture(), {11}, interval=2, ads_interval=3, max_age=5, clock=lambda: clock[0])
        match = AuthMatch("multi", "operator", "", "operations", 11)
        self.assertTrue(sync.refresh_profiles())
        clock[0] = 4.
        self.assertTrue(sync.refresh())
        self.assertEqual(sync.resolve(match).profile_store_pairs, ((101, 901), (102, 902)))
        clock[0] = 5.
        self.assertEqual(sync.resolve(match).allowed_sids, (101, 102))
        self.assertEqual(sync.resolve(match).profile_store_pairs, ())

    def test_weekly_override_uses_snapshot_and_rejects_expired_profiles(self) -> None:
        fixture = ERPScopeFixture()
        clock = [0.]
        sync = ERPScopeRefresh(fixture, {11}, clock=lambda: clock[0])
        member = AuthMatch("multi", "operator", "", "operations", 11)
        with patch.dict("os.environ", {"LINGXING_MCP_ROLE_TOOLS": '{"operations":["lingxing_asin_weekly_rollup"]}'}):
            app = LingxingMCPApplication(service=fixture, erp_scope=sync)
        fixture.asin_weekly_rollup = Mock(return_value={"data": []})
        self.assertTrue(sync.refresh())
        self.assertTrue(sync.refresh_profiles())
        args = {"sid": 101, "asin": "fixture", "start_date": "2026-12-08", "end_date": "2026-12-08"}
        app.call_tool("lingxing_asin_weekly_rollup", args, member)
        self.assertEqual(fixture.asin_weekly_rollup.call_args.kwargs["profile_id"], 901)
        with self.assertRaisesRegex(LingxingConfigError, "不属于指定店铺"):
            app.call_tool("lingxing_asin_weekly_rollup", {**args, "profile_id": 902}, member)
        clock[0] = 899.
        self.assertTrue(sync.refresh())
        clock[0] = 900.
        with self.assertRaisesRegex(LingxingConfigError, "无法唯一确定"):
            app.call_tool("lingxing_asin_weekly_rollup", args, member)
        self.assertEqual(fixture.asin_weekly_rollup.call_count, 1)
        self.assertEqual(fixture.metadata_calls.count("ads"), 1)

    def test_ad_catalog_refresh_can_revoke_profile_without_revoking_store(self) -> None:
        fixture = ERPScopeFixture()
        sync = ERPScopeRefresh(fixture, {11})
        member = AuthMatch("multi", "operator", "", "operations", 11)
        app = LingxingMCPApplication(service=fixture, erp_scope=sync)
        handler = Mock(return_value={"data": []})
        app.tools["lingxing_ads_sp_campaigns"].handler = handler
        self.assertTrue(sync.refresh())
        self.assertTrue(sync.refresh_profiles())
        app.call_tool("lingxing_ads_sp_campaigns", {"sid": 101}, member)
        fixture.ads = [{**fixture.ads[0], "sid": 103, "status": -1.0}, *fixture.ads]
        self.assertTrue(sync.refresh_profiles())
        self.assertEqual(sync.resolve(member).allowed_sids, (101, 102))
        with self.assertRaisesRegex(LingxingConfigError, "无权访问广告 Profile ID"):
            app.call_tool("lingxing_ads_sp_campaigns", {"sid": 101, "profile_id": 901}, member)
        self.assertEqual(handler.call_count, 1)

    def test_ad_scope_rejects_duplicate_identity_and_late_publication(self) -> None:
        fixture = ERPScopeFixture()
        sync = ERPScopeRefresh(fixture, {11})
        member = AuthMatch("multi", "operator", "", "operations", 11)
        self.assertTrue(sync.refresh())
        self.assertTrue(sync.refresh_profiles())
        original = fixture.ads[:]
        for status in (1, -1):
            with self.subTest(status=status), self.assertLogs("lib.lingxing_openapi.erp_scope", level="WARNING"):
                record = {**original[0], "status": status}
                fixture.ads = [record, original[1], {**record, "sid": "0101", "profile_id": "0901", "name": "renamed"}]
                self.assertFalse(sync.refresh_profiles())
                self.assertEqual(sync.resolve(member).allowed_profile_ids, ())
        fixture.ads = original
        with patch("lib.lingxing_openapi.client.time.monotonic", side_effect=[10, 71]), self.assertLogs(
            "lib.lingxing_openapi.erp_scope", level="WARNING",
        ):
            self.assertFalse(sync.refresh_profiles())
        self.assertEqual(sync.resolve(member).allowed_sids, (101, 102))
        self.assertEqual(sync.resolve(member).allowed_profile_ids, ())

    def test_sync_endpoints_use_conservative_shared_bucket(self) -> None:
        with patch.dict("os.environ", {"LINGXING_OPENAPI_RATE_LIMIT_OVERRIDES": "", "LINGXING_OPENAPI_RATE_LIMIT_DEFAULT_RPS": "20"}):
            for endpoint in (ACCOUNT_LIST, SELLER_LIST, "/basicOpen/baseData/account/list"):
                rule = rate_limit_rule_for_endpoint(endpoint)
                self.assertEqual((rule.rate_per_second, rule.burst), (1.0, 1))
