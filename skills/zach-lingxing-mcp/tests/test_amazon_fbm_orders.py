from __future__ import annotations

import http.client
import io
import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from lib.lingxing_openapi.amazon_fbm_orders import (
    DELIVERY_ENDPOINT, DETAIL_ENDPOINT, LIST_ENDPOINT, MAX_SHOP_REQUESTS_PER_CALL, STORE_ENDPOINT,
    TOOL_NAME, AmazonFbmOrders,
)
from lib.lingxing_openapi.audit import MAX_AUDIT_BODY_BYTES, MCPAuditLogger, build_audit_event
from lib.lingxing_openapi.auth import AuthMatch
from lib.lingxing_openapi.client import LingxingOpenAPIClient
from lib.lingxing_openapi.erp_scope import ACCOUNT_LIST, SELLER_LIST, ERPScopeRefresh
from lib.lingxing_openapi.errors import LingxingConfigError
from lib.lingxing_openapi.mcp import LingxingMCPApplication, create_http_server
from lib.lingxing_openapi.report_access import ReportAccess

MEMBER = AuthMatch("multi", "operator", "", "operations", 101)
OTHER = AuthMatch("multi", "another", "", "operations", 101)
SHOP = 123
NUM = "103318489501696512"
ARGS = {"sid": SHOP, "action": "list", "start_time": "2026-11-20", "end_time": "2026-12-15"}
ALL = {key: value for key, value in ARGS.items() if key != "sid"}
DELIVERY = {**ARGS, "time_type": "delivery_time", "start_time": "2026-12-15", "statuses": [2]}


def timestamp(value):
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone(timedelta(hours=8))).timestamp())


def indexed(*rows):
    return {"data": {"list": list(rows), "total": str(len(rows))}}


def directory():
    return indexed({"platform_code": "10001", "store_id": "9001", "sid": SHOP, "store_name": "Alpha US"},
                   {"platform_code": "10001", "store_id": "9002", "sid": SHOP + 1, "store_name": "Beta US"})


def shipped(number=NUM):
    return {"global_order_no": number, "store_id": "9001", "delivery_type": 2, "status": 6,
            "global_delivery_time": timestamp("2026-12-15 00:00:00"),
            "global_purchase_time": timestamp("2026-10-01 10:00:00"), "remark": "PRIVATE_ONLY"}


def native(*numbers):
    return {"data": [{"order_number": n, "purchase_time": "2026-10-01 10:00:00",
                      "status": "已发货", "platform_list": ["0001"]} for n in numbers], "total": len(numbers)}


def list_page():
    return {"data": [{"order_number": NUM, "status": "待发货", "platform_list": [451],
                      "warehouse_name": "Example", "customer_comment": "PRIVATE_ONLY"}], "total": 1}


def detail():
    return {"data": {"order_number": NUM, "order_status": "待发货", "platform": "AMAZON",
                     "shop_name": " Alpha US ", "tracking_number": "test-track", "buyer_message": "PRIVATE_ONLY",
                     "gross_profit_amount": "PRIVATE_ONLY", "order_item": [
                         {"platform_order_id": "000987", "MSKU": "FBM-A", "quality": 2,
                          "attachments": ["PRIVATE_ONLY"], "pic_url": "PRIVATE_ONLY"},
                     ]}}


class AmazonFbmOrdersTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.now = 1000.0
        self.service = SimpleNamespace(client=self.client)
        self.scope = ERPScopeRefresh(self.service, {101}, clock=lambda: self.now)
        self.scope._snapshot = (self.now, {101: (SHOP, SHOP + 1)})
        self.scope._seller_names = {SHOP: "alpha us", SHOP + 1: "beta us"}
        self.app = LingxingMCPApplication(self.service, erp_scope=self.scope)
        self.app.role_tool_names["operations"].discard(TOOL_NAME)

    def enable(self):
        self.app.role_tool_names["operations"].add(TOOL_NAME)

    def test_builtin_operations_allows_only_scoped_http_members(self):
        app = LingxingMCPApplication(self.service, erp_scope=self.scope)
        self.assertIn(TOOL_NAME, {t["name"] for t in app.list_tools(MEMBER)})
        self.assertNotIn(TOOL_NAME, {t["name"] for t in app.list_tools(None)})
        self.assertNotIn(TOOL_NAME, {t["name"] for t in app.list_tools(AuthMatch("multi", "fin", "", "finance", 101))})
        with patch.dict("os.environ", {"LINGXING_MCP_ROLE_TOOLS": '{"operations":["lingxing_seller_lists"]}'}):
            overridden = LingxingMCPApplication(self.service, erp_scope=self.scope)
        self.assertNotIn(TOOL_NAME, {t["name"] for t in overridden.list_tools(MEMBER)})

    def rpc(self, args, member=MEMBER):
        return self.app.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": TOOL_NAME, "arguments": args}}, member)["result"]

    def reference(self):
        self.enable()
        self.client.post_json.return_value = list_page()
        result = self.rpc(ARGS)
        self.assertFalse(result["isError"])
        return result["structuredContent"]["data"]["items"][0]["order_ref"]

    def test_test_only_visibility_and_no_role_expansion(self):
        self.assertNotIn(TOOL_NAME, {t["name"] for t in self.app.list_tools(MEMBER)})
        self.assertTrue(self.rpc(ARGS)["isError"])
        self.enable()
        self.assertIn(TOOL_NAME, {t["name"] for t in self.app.list_tools(MEMBER)})
        self.app.role_tool_names["finance"].add(TOOL_NAME)
        for member in (None, AuthMatch("single", "bootstrap", "", "operations", 101),
                       AuthMatch("multi", "fin", "", "finance", 101)):
            self.assertNotIn(TOOL_NAME, {t["name"] for t in self.app.list_tools(member)})
            self.assertTrue(self.rpc(ARGS, member)["isError"])
        self.client.post_json.assert_not_called()

    def test_documented_list_and_detail_fields_and_data_minimization(self):
        self.enable()
        self.client.post_json.side_effect = [list_page(), detail()]
        res = self.rpc({**ARGS, "statuses": [5, 4], "length": 2})
        data = res["structuredContent"]["data"]
        self.assertFalse(res["isError"])
        self.assertEqual((data["total"], data["page"], data["has_more"]), (1, 1, False))
        order = data["items"][0]
        self.assertEqual((order["order_number"], order["platform_order_ids"]), (NUM, ["451"]))
        call = self.client.post_json.call_args
        self.assertEqual(call.args, (LIST_ENDPOINT, {
            "sid": "123", "page": 1, "length": 2, "order_status": "4,5",
            "start_time": "2026-11-20 00:00:00", "end_time": "2026-12-15 23:59:59",
        }))
        result = self.rpc({"action": "detail", "sid": SHOP, "order_ref": order["order_ref"]})
        self.assertFalse(result["isError"])
        self.assertEqual(self.client.post_json.call_args.args, (DETAIL_ENDPOINT, {"order_number": NUM}))
        self.assertEqual(result["structuredContent"]["data"]["items"][0]["quality"], 2)
        for reply in (res, result):
            self.assertNotIn("PRIVATE_ONLY", json.dumps(reply))

    def test_detail_reference_is_member_store_order_and_expiry_bound(self):
        ref = self.reference()
        args = {"action": "detail", "sid": SHOP, "order_ref": ref}
        self.client.post_json.reset_mock()
        for request, user in ((args, OTHER), ({**args, "sid": SHOP + 1}, MEMBER),
                              ({**args, "order_ref": ref + "x"}, MEMBER),
                              ({"action": "detail", "sid": SHOP, "order_number": NUM}, MEMBER)):
            self.assertTrue(self.rpc(request, user)["isError"])
        self.client.post_json.assert_not_called()
        engine = AmazonFbmOrders(self.client, ReportAccess(), clock=lambda: self.now)
        issued = engine.call(MEMBER, ARGS, lambda: {SHOP: "alpha us"})["data"]["items"][0]["order_ref"]
        self.now += 901
        self.client.post_json.reset_mock()
        with self.assertRaises(LingxingConfigError):
            engine.call(MEMBER, {**args, "order_ref": issued}, lambda: {SHOP: "alpha us"})
        self.client.post_json.assert_not_called()

    def test_purchase_mode_is_the_unchanged_default(self):
        self.enable()
        self.client.post_json.return_value = list_page()
        a = self.rpc(ARGS)["structuredContent"]["data"]
        b = self.rpc({**ARGS, "time_type": "purchase_time"})["structuredContent"]["data"]
        self.assertEqual((a["time_type"], b["time_type"]), ("purchase_time", "purchase_time"))
        one, two = self.client.post_json.call_args_list
        self.assertEqual(one, two)
        self.assertEqual(one.args[0], LIST_ENDPOINT)
        self.assertNotIn("time_type", one.args[1])

    def test_delivery_limits_candidate_source_and_reconciles_older_native_purchases(self):
        self.enable()
        second = str(int(NUM) + 1)
        late = {**shipped(second), "global_delivery_time": timestamp("2026-12-15 23:59:59")}
        self.client.post_json.side_effect = [directory(), indexed(shipped(), late), native(second, "99", NUM), detail()]
        data = self.rpc({k: v for k, v in DELIVERY.items() if k != "statuses"})["structuredContent"]["data"]
        self.assertEqual((data["time_type"], data["total"]), ("delivery_time", 2))
        self.assertEqual([(r["order_number"], r["delivery_time"]) for r in data["items"]],
                         [(NUM, "2026-12-15 00:00:00"), (second, "2026-12-15 23:59:59")])
        self.assertNotIn("PRIVATE_ONLY", json.dumps(data))
        catalog, index, fbm = self.client.post_json.call_args_list
        self.assertEqual(catalog.args[0], STORE_ENDPOINT)
        self.assertEqual(catalog.args[1]["platform_code"], [10001])
        self.assertEqual(index.args, (DELIVERY_ENDPOINT, {
            "platform_code": [10001], "store_id": ["9001"], "order_status": 6, "include_delete": False,
            "date_type": "global_delivery_time", "offset": 0, "length": 100,
            "start_time": timestamp("2026-12-15") - 1, "end_time": timestamp("2026-12-16"),
        }))
        self.assertEqual(fbm.args, (LIST_ENDPOINT, {
            "sid": str(SHOP), "order_status": "2", "start_time": "2026-10-01 10:00:00",
            "end_time": "2026-10-01 10:00:00", "page": 1, "length": 100,
        }))
        ref = data["items"][0]["order_ref"]
        self.assertFalse(self.rpc({"action": "detail", "sid": SHOP, "order_ref": ref})["isError"])

    def test_invalid_delivery_filters_never_send(self):
        self.enable()
        for override in ({"statuses": [5]}, {"statuses": [2, 6]}, {"time_type": "global_mark_time"},
                         {"time_type": None}, {"store_id": "9001"}, {"action": "detail"},
                         {"start_time": "2026-11-15"}):
            self.assertTrue(self.rpc({**DELIVERY, **override})["isError"])
        self.client.post_json.assert_not_called()

    def test_delivery_identity_and_date_mismatches_fail_closed(self):
        self.enable()
        bad_catalog = directory()
        bad_catalog["data"]["list"][1]["store_id"] = "9001"
        cases = [[bad_catalog], [indexed()], [directory(), indexed(shipped(), shipped())]]
        for change in ({"store_id": "9002"}, {"platform_code": "10002"}, {"status": 5},
                       {"delivery_type": 1}, {"global_delivery_time": timestamp("2026-12-16")},
                       {"global_delivery_time": timestamp("2026-12-15") - 1}, {"global_purchase_time": None}):
            cases.append([directory(), indexed({**shipped(), **change})])
        for change in ({"order_number": "999"}, {"status": "待发货"}, {"sid": SHOP + 1},
                       {"purchase_time": "2026-10-01 10:00:01"}):
            page = native(NUM)
            page["data"][0].update(change)
            cases.append([directory(), indexed(shipped()), page])
        for responses in cases:
            with self.subTest(responses=responses):
                self.client.post_json.side_effect = responses
                result = self.rpc(DELIVERY)["structuredContent"]
                self.assertEqual(result["error"]["code"], "fbm_order_unverified")
                self.assertNotIn("data", result)
                self.assertNotIn("PRIVATE_ONLY", json.dumps(result))

    def test_delivery_cursor_pins_mode_shop_and_member_in_both_scopes(self):
        self.enable()
        second = str(int(NUM) + 1)
        for single in (True, False):
            with self.subTest(single=single):
                self.scope._snapshot = (self.now, {101: (SHOP,)})
                args = {**DELIVERY, "length": 1}
                if not single:
                    del args["sid"]
                self.client.post_json.side_effect = [directory(), indexed(shipped(), shipped(second)), native(NUM)]
                data = self.rpc(args)["structuredContent"]["data"]
                nxt = {"action": "list", "cursor": data["next_cursor"]}
                if single:
                    nxt["sid"] = SHOP
                self.assertTrue(self.rpc(nxt, OTHER)["isError"])
                self.assertTrue(self.rpc({**nxt, "time_type": "purchase_time"})["isError"])
                changed = directory()
                changed["data"]["list"][0]["store_id"] = "9901"
                self.client.post_json.side_effect = [changed]
                self.assertTrue(self.rpc(nxt)["isError"])
                changed_page = indexed(shipped(), shipped("999999999999999999"))
                self.client.post_json.side_effect = [directory(), changed_page]
                error = self.rpc(nxt)["structuredContent"]["error"]
                self.assertEqual(error["code"], "fbm_order_page_changed")
                page = indexed(shipped(second), shipped())
                self.client.post_json.side_effect = [directory(), page, native(second)]
                final = self.rpc(nxt)["structuredContent"]["data"]
                self.assertEqual(self.client.post_json.call_args_list[-2].args[1]["offset"], 0)
                self.assertEqual((final["time_type"], final["total"], final["has_more"]), ("delivery_time", 2, False))
                self.assertEqual(final["items"][0]["order_number"], second)

    def test_delivery_shuffled_batches_cross_boundaries_without_gaps(self):
        self.enable()
        self.scope._snapshot = (self.now, {101: (SHOP,)})
        numbers = [str(int(NUM) + i) for i in range(151)]
        for single in (True, False):
            offsets = []
            def upstream(path, body, **kwargs):
                if path == STORE_ENDPOINT:
                    return directory()
                if path == DELIVERY_ENDPOINT:
                    offset = body["offset"]
                    batch = numbers[offset:offset + 100]
                    if offset in offsets:
                        batch.reverse()
                    offsets.append(offset)
                    page = indexed(*(shipped(n) for n in batch))
                    page["data"]["total"] = str(len(numbers))
                    return page
                begin = (body["page"] - 1) * 100
                return {**native(*numbers[begin:begin + 100]), "total": len(numbers)}
            self.client.post_json.side_effect = upstream
            args = {**DELIVERY, "length": 51}
            if not single:
                del args["sid"]
            found = []
            for _ in range(3):
                result = self.rpc(args)["structuredContent"]["data"]
                found.extend(row["order_number"] for row in result["items"])
                args = {"action": "list", "cursor": result["next_cursor"]}
                if single:
                    args["sid"] = SHOP
            self.assertEqual(offsets, [0, 0, 100, 100])
            self.assertEqual(found, numbers)
            self.assertFalse(result["has_more"])
            self.assertEqual(result["total"], 151)

    def test_delivery_native_pagination_and_empty_store(self):
        self.enable()
        first = native(*(str(i) for i in range(1, 101)))
        first["total"] = 101
        last = native(NUM)
        last["total"] = 101
        self.client.post_json.side_effect = [directory(), indexed(shipped()), first, last]
        self.assertFalse(self.rpc(DELIVERY)["isError"])
        self.assertEqual(self.client.post_json.call_args.args[1]["page"], 2)
        self.client.post_json.side_effect = [directory(), indexed(), indexed()]
        data = self.rpc({k: v for k, v in DELIVERY.items() if k != "sid"})["structuredContent"]["data"]
        self.assertEqual((data["total"], data["completed_store_count"]), (0, 2))

    def test_delivery_reconciliation_limit_never_returns_partial_results(self):
        self.enable()
        second = str(int(NUM) + 1)
        first = native(NUM, *(str(i) for i in range(1, 100)))
        first["total"] = 101
        self.client.post_json.side_effect = [directory(), indexed(shipped(), shipped(second)), first]
        with patch("lib.lingxing_openapi.amazon_fbm_orders.MAX_RECONCILIATION_PAGES", 1):
            result = self.rpc(DELIVERY)["structuredContent"]
        self.assertEqual(result["error"]["code"], "fbm_reconciliation_limit")
        self.assertNotIn("data", result)

    def test_delivery_splits_distant_purchase_days_preserving_stable_order(self):
        self.enable()
        second = str(int(NUM) + 1)
        recent = {**shipped(second), "global_purchase_time": timestamp("2026-12-14 12:34:56")}
        page = native(second)
        page["data"][0]["purchase_time"] = "2026-12-14 12:34:56"
        self.client.post_json.side_effect = [directory(), indexed(recent, shipped()), native(NUM), page]
        rows = self.rpc(DELIVERY)["structuredContent"]["data"]["items"]
        self.assertEqual([r["order_number"] for r in rows], [NUM, second])
        self.assertEqual(self.client.post_json.call_args.args[1]["start_time"], "2026-12-14 12:34:56")

    def test_delivery_rejects_invalid_unsliced_tail_before_exposing_totals(self):
        self.enable()
        self.scope._snapshot = (self.now, {101: (SHOP,)})
        for override in ({"sid": SHOP + 1}, {"store_id": "9002"}, {"store_name": "Beta US"},
                         {"platform_code": "10002"}, {"delivery_type": 1}, {"status": 5},
                         {"global_delivery_time": timestamp("2026-12-16")}, {"global_order_no": NUM},
                         {"global_purchase_time": None}):
            with self.subTest(override=override):
                self.client.post_json.reset_mock()
                tail = {**shipped("999"), **override}
                self.client.post_json.side_effect = [directory(), indexed(shipped(), tail)]
                result = self.rpc({**DELIVERY, "length": 1})["structuredContent"]
                self.assertEqual(result["error"]["code"], "fbm_order_unverified")
                self.assertNotIn("data", result)
                self.assertEqual(self.client.post_json.call_count, 2)

    def test_delivery_all_cursor_pins_finished_and_unvisited_shops(self):
        self.enable()
        args = {k: v for k, v in DELIVERY.items() if k != "sid"}
        self.client.post_json.side_effect = [directory(), indexed(shipped()), native(NUM)]
        cursor = self.rpc(args)["structuredContent"]["data"]["next_cursor"]
        for i in (0, 1):
            changed = directory()
            changed["data"]["list"][i]["store_id"] = "9999"
            self.client.post_json.reset_mock()
            self.client.post_json.side_effect = [changed]
            reply = self.rpc({"action": "list", "cursor": cursor})["structuredContent"]
            self.assertEqual(reply["error"]["code"], "erp_scope_changed")
            self.assertNotIn("data", reply)
            self.assertEqual(self.client.post_json.call_count, 1)
        self.client.post_json.side_effect = [directory(), indexed()]
        final = self.rpc({"action": "list", "cursor": cursor})["structuredContent"]["data"]
        self.assertEqual((final["total"], final["has_more"]), (1, False))

    def test_delivery_isolates_single_second_on_busy_purchase_day(self):
        self.enable()
        def upstream(path, body, **kwargs):
            if path == STORE_ENDPOINT:
                return directory()
            if path == DELIVERY_ENDPOINT:
                return indexed(shipped())
            if body["start_time"] == body["end_time"] == "2026-10-01 10:00:00":
                return native(NUM)
            return {**native(*(str(i) for i in range(1, 101))), "total": 1001}
        self.client.post_json.side_effect = upstream
        data = self.rpc({**DELIVERY, "length": 1})["structuredContent"]["data"]
        self.assertEqual(data["items"][0]["order_number"], NUM)
        self.assertEqual(self.client.post_json.call_count, 3)

    def test_delivery_bisects_over_budget_native_windows(self):
        self.enable()
        second = {**shipped("777"), "global_purchase_time": timestamp("2026-10-01 15:00:00")}
        busy = {**native(*(str(i) for i in range(1, 101))), "total": 1001}
        last = native("777")
        last["data"][0]["purchase_time"] = "2026-10-01 15:00:00"
        self.client.post_json.side_effect = [directory(), indexed(shipped(), second), busy, native(NUM), last]
        data = self.rpc(DELIVERY)["structuredContent"]["data"]
        self.assertEqual([r["order_number"] for r in data["items"]], ["777", NUM])
        windows = [(c.args[1]["start_time"], c.args[1]["end_time"]) for c in self.client.post_json.call_args_list[2:]]
        early, late = "2026-10-01 10:00:00", "2026-10-01 15:00:00"
        self.assertEqual(windows, [(early, late), (early, early), (late, late)])

    def test_delivery_revocation_during_lookup_withholds_results(self):
        self.enable()
        def upstream(path, body, **kwargs):
            if path == STORE_ENDPOINT:
                return directory()
            if path == DELIVERY_ENDPOINT:
                return indexed(shipped())
            self.scope._snapshot = (self.now, {101: ()})
            return native(NUM)
        self.client.post_json.side_effect = upstream
        result = self.rpc(DELIVERY)
        self.assertTrue(result["isError"])
        self.assertNotIn("data", result["structuredContent"])

    def test_rejects_wrong_detail_identity_without_leaking(self):
        ref = self.reference()
        for updates in ({"shop_name": "Beta US"}, {"order_number": "12345"}, {"platform": "SHOPIFY"}, {"sid": SHOP + 1}):
            payload = detail()
            payload["data"].update(updates)
            self.client.post_json.return_value = payload
            r = self.rpc({"action": "detail", "sid": SHOP, "order_ref": ref})
            self.assertTrue(r["isError"])
            self.assertNotIn("PRIVATE_ONLY", json.dumps(r))
            self.assertEqual(r["structuredContent"]["error"]["code"], "fbm_order_unverified")

    def test_invalid_list_and_scope_rejected_before_send(self):
        self.enable()
        for override in ({"sid": SHOP + 9}, {"sid": True}, {"statuses": [3, True]}, {"length": 101},
                         {"start_time": "2025-01-01"}, {"order_ref": "unknown"}, {"page": 2}):
            self.assertTrue(self.rpc({**ARGS, **override})["isError"])
        self.client.post_json.assert_not_called()
        for payload in ({"data": [{"sid": SHOP + 1, "order_number": NUM}], "total": 1},
                        {"data": [], "total": 1}, {"data": [], "total": True}):
            self.client.post_json.return_value = payload
            self.assertEqual(self.rpc(ARGS)["structuredContent"]["error"]["code"], "fbm_order_unverified")
        self.client.post_json.return_value = {"data": [], "total": "0"}
        self.assertEqual(self.rpc(ARGS)["structuredContent"]["data"]["items"], [])

    def test_cursor_verifies_owner_filters_adjacent_rows_and_total(self):
        self.enable()
        first = list_page()
        first["total"] = 2
        self.client.post_json.return_value = first
        data = self.rpc({**ARGS, "length": 1})["structuredContent"]["data"]
        request = {"action": "list", "sid": SHOP, "cursor": data["next_cursor"]}
        self.assertTrue(data["has_more"])
        self.client.post_json.reset_mock()
        self.assertTrue(self.rpc(request, OTHER)["isError"])
        self.assertTrue(self.rpc({**request, "length": 2})["isError"])
        self.assertTrue(self.rpc({**request, "cursor": data["items"][0]["order_ref"]})["isError"])
        self.client.post_json.assert_not_called()
        self.assertEqual(self.rpc(request)["structuredContent"]["error"]["code"], "fbm_order_page_changed")
        second = list_page()
        second["data"][0]["order_number"] = "103318489501696513"
        second["total"] = 3
        self.client.post_json.return_value = second
        self.assertEqual(self.rpc(request)["structuredContent"]["error"]["code"], "fbm_order_page_changed")
        second["total"] = 2
        self.client.post_json.return_value = second
        result = self.rpc(request)["structuredContent"]["data"]
        self.assertEqual((result["page"], result["has_more"], result["next_cursor"]), (2, False, None))
        self.assertEqual(self.client.post_json.call_args.args[1]["page"], 2)

    def test_cursor_rejects_duplicates_from_nonadjacent_pages_in_both_modes(self):
        self.enable()
        for selection in ({"sid": SHOP}, {}):
            with self.subTest(selection=selection):
                first, second = list_page(), list_page()
                first["total"] = second["total"] = 3
                second["data"][0]["order_number"] = str(int(NUM) + 1)
                self.client.post_json.side_effect = [first, second, first]
                a = self.rpc({**ALL, **selection, "length": 1})["structuredContent"]["data"]
                b = self.rpc({"action": "list", **selection, "cursor": a["next_cursor"]})["structuredContent"]["data"]
                r = self.rpc({"action": "list", **selection, "cursor": b["next_cursor"]})
                self.assertTrue(r["isError"])
                self.assertEqual(r["structuredContent"]["error"]["code"], "fbm_order_page_changed")
                self.assertNotIn("data", r["structuredContent"])

    def test_list_fails_when_page_or_history_capacity_would_truncate(self):
        self.enable()
        first = list_page()
        first["total"] = 2
        self.client.post_json.return_value = first
        for selection in ({"sid": SHOP}, {}):
            for limit in ("MAX_PAGES_PER_SHOP", "MAX_REFERENCE_LENGTH"):
                with self.subTest(selection=selection, limit=limit), patch(
                    f"lib.lingxing_openapi.amazon_fbm_orders.{limit}", 1,
                ):
                    r = self.rpc({**ALL, **selection, "length": 1})
                    self.assertTrue(r["isError"])
                    self.assertEqual(r["structuredContent"]["error"]["code"], "fbm_order_scope_limit")
                    self.assertNotIn("data", r["structuredContent"])

    def test_empty_authorized_scope_is_not_a_successful_empty_order_list(self):
        self.enable()
        self.scope._snapshot = (self.now, {101: ()})
        self.assertNotIn(TOOL_NAME, {t["name"] for t in self.app.list_tools(MEMBER)})
        r = self.rpc(ALL)
        self.assertTrue(r["isError"])
        self.assertEqual(r["structuredContent"]["error"]["code"], "fbm_order_denied")
        self.client.post_json.assert_not_called()

    def test_detail_expiry_blocks_after_limiter_wait_and_after_response(self):
        engine = AmazonFbmOrders(self.client, ReportAccess(), clock=lambda: self.now)
        scope = lambda: {SHOP: "alpha us"}
        self.client.post_json.return_value = list_page()
        ref = engine.call(MEMBER, ARGS, scope)["data"]["items"][0]["order_ref"]
        q = {"action": "detail", "sid": SHOP, "order_ref": ref}
        real = LingxingOpenAPIClient(app_id="TEST_APP", app_secret="TEST_SECRET")
        engine.client = real
        def elapsed(*_):
            self.now += 2
        self.now = 1899.0
        with patch.object(real, "_build_public_query", return_value={"access_token": "TEST_TOKEN"}), \
             patch.object(real, "_apply_rate_limit", side_effect=elapsed), \
             patch("lib.lingxing_openapi.client.urllib.request.urlopen") as transport:
            with self.assertRaisesRegex(LingxingConfigError, "fbm_order_invalid"):
                engine.call(MEMBER, q, scope)
            transport.assert_not_called()

        self.now = 1899.0
        engine.client = self.client
        def late_response(*args, **kwargs):
            elapsed()
            return detail()
        self.client.post_json.side_effect = late_response
        with self.assertRaisesRegex(LingxingConfigError, "fbm_order_invalid"):
            engine.call(MEMBER, q, scope)

    def test_detail_keeps_long_numeric_order_item_ids_as_text(self):
        ref = self.reference()
        payload = detail()
        value = 12345678901234567890
        payload["data"]["order_item"][0].update({"platform_order_id": value, "order_item_no": value})
        self.client.post_json.return_value = payload
        row = self.rpc({"action": "detail", "sid": SHOP, "order_ref": ref})["structuredContent"]["data"]["items"][0]
        self.assertEqual((row["platform_order_id"], row["order_item_no"], row["quality"]), (str(value), str(value), 2))

    def test_oversized_request_audit_minimizes_fields_without_parsing_tool(self):
        body = json.dumps({"method": "tools/call", "params": {"name": TOOL_NAME}}).encode()
        body += b" " * MAX_AUDIT_BODY_BYTES
        event = build_audit_event(audit_id="test", auth_match=MEMBER, body=body, status=200,
                                  payload={"result": {"structuredContent": {"data": {"record_count": 2}}}},
                                  duration_ms=4, response_bytes=1024, delivered=True)
        self.assertEqual(event["mcp_method"], "oversized_request")
        for key in ("tool", "role", "request_bytes", "response_bytes", "record_count"):
            self.assertNotIn(key, event)

    def test_all_scope_keeps_filters_and_pages_single_shops_without_widening(self):
        self.enable()
        self.scope._seller_names[SHOP + 2] = "not yet authorized"
        first, second, third = list_page(), list_page(), list_page()
        first["total"] = second["total"] = "2"
        second["data"][0]["order_number"] = "103318489501696513"
        third["data"][0]["order_number"] = "103318489501696514"
        self.client.post_json.side_effect = [first, second, third]
        page1 = self.rpc({**ALL, "length": 1, "statuses": [5]})["structuredContent"]["data"]
        self.assertEqual((page1["scope"], page1["store_count"], page1["completed_store_count"], page1["total"]),
                         ("all_authorized", 2, 0, None))
        self.assertEqual(page1["items"][0]["sid"], SHOP)
        self.assertEqual(page1["items"][0]["shop_name"], "alpha us")
        cursor = {"action": "list", "cursor": page1["next_cursor"]}
        self.assertTrue(self.rpc(cursor, OTHER)["isError"])
        self.assertTrue(self.rpc({**cursor, "sid": SHOP})["isError"])
        self.assertTrue(self.rpc({**cursor, "length": 2})["isError"])
        self.assertEqual(self.client.post_json.call_count, 1)

        self.scope._snapshot = (self.now, {101: (SHOP, SHOP + 1, SHOP + 2)})
        page2 = self.rpc(cursor)["structuredContent"]["data"]
        self.assertEqual((page2["completed_store_count"], page2["total"]), (1, None))
        page3 = self.rpc({"action": "list", "cursor": page2["next_cursor"]})["structuredContent"]["data"]
        self.assertEqual((page3["store_count"], page3["completed_store_count"], page3["total"], page3["has_more"]),
                         (2, 2, 3, False))
        row = page3["items"][0]
        self.assertEqual((row["sid"], row["shop_name"]), (SHOP + 1, "beta us"))
        self.assertIsNone(page3["next_cursor"])
        bodies = [call.args[1] for call in self.client.post_json.call_args_list]
        self.assertEqual([(b["sid"], b["page"], b["length"], b["order_status"]) for b in bodies],
                         [(str(SHOP), 1, 1, "5"), (str(SHOP), 2, 1, "5"), (str(SHOP + 1), 1, 1, "5")])

        wrong = {"action": "detail", "sid": SHOP, "order_ref": row["order_ref"]}
        self.assertTrue(self.rpc(wrong)["isError"])
        self.assertEqual(self.client.post_json.call_count, 3)
        self.client.post_json.side_effect = None
        payload = detail()
        payload["data"].update({"shop_name": "Beta US", "order_number": row["order_number"]})
        self.client.post_json.return_value = payload
        self.assertFalse(self.rpc({**wrong, "sid": row["sid"]})["isError"])

    def test_all_scope_caps_empty_calls_and_returns_total_only_when_done(self):
        self.enable()
        shops = tuple(range(10, 10 + MAX_SHOP_REQUESTS_PER_CALL + 1))
        self.scope._seller_names = {sid: str(sid) for sid in shops}
        self.scope._snapshot = (self.now, {101: shops})
        self.client.post_json.return_value = {"data": [], "total": 0}
        first = self.rpc(ALL)["structuredContent"]["data"]
        self.assertEqual(self.client.post_json.call_count, MAX_SHOP_REQUESTS_PER_CALL)
        self.assertEqual((first["items"], first["total"], first["has_more"]), ([], None, True))
        self.assertEqual(first["completed_store_count"], MAX_SHOP_REQUESTS_PER_CALL)
        last = self.rpc({"action": "list", "cursor": first["next_cursor"]})["structuredContent"]["data"]
        self.assertEqual((last["total"], last["has_more"], last["next_cursor"]), (0, False, None))
        self.assertEqual(self.client.post_json.call_count, len(shops))

    def test_all_scope_blocks_continuation_when_a_store_is_revoked_or_renamed(self):
        ref = self.reference()
        self.assertTrue(self.rpc({**ALL, "sid": None})["isError"])
        self.assertTrue(self.rpc({"action": "detail", "order_ref": ref})["isError"])
        first = self.rpc(ALL)["structuredContent"]["data"]
        args = {"action": "list", "cursor": first["next_cursor"]}
        self.client.post_json.reset_mock()
        self.scope._snapshot = (self.now, {101: (SHOP + 1,)})
        r = self.rpc(args)
        self.assertEqual(r["structuredContent"]["error"]["code"], "erp_scope_changed")
        self.scope._snapshot = (self.now, {101: (SHOP, SHOP + 1)})
        self.scope._seller_names[SHOP + 1] = "changed"
        self.assertEqual(self.rpc(args)["structuredContent"]["error"]["code"], "erp_scope_changed")
        self.client.post_json.assert_not_called()

    def test_all_scope_discards_rows_when_another_store_is_revoked_during_send(self):
        self.enable()
        def respond(*args, **kwargs):
            self.scope._snapshot = (self.now, {101: (SHOP,)})
            return list_page()
        self.client.post_json.side_effect = respond
        result = self.rpc(ALL)
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["error"]["code"], "erp_scope_changed")
        self.assertNotIn(NUM, json.dumps(result))
        self.client.post_json.assert_called_once()

    def test_all_scope_full_size_page_can_continue_with_149_shops(self):
        self.enable()
        shops = tuple(range(7800, 7949))
        self.scope._snapshot = (self.now, {101: shops})
        self.scope._seller_names = {sid: f"shop {sid}" for sid in shops}
        base = list_page()["data"][0]
        self.client.post_json.side_effect = [
            {"total": 101, "data": [{**base, "order_number": str(int(NUM) + i)} for i in range(100)]},
            {"total": 101, "data": [{**base, "order_number": str(int(NUM) + 100)}]},
        ]
        first = self.rpc({**ALL, "length": 100})["structuredContent"]["data"]
        self.assertEqual((len(first["items"]), first["store_count"]), (100, 149))
        second = self.rpc({"action": "list", "cursor": first["next_cursor"]})["structuredContent"]["data"]
        self.assertEqual(second["completed_store_count"], 1)
        self.assertEqual(second["items"][0]["sid"], 7800)

    def test_list_defaults_to_beijing_today_in_both_modes(self):
        now = datetime.fromisoformat("2026-12-17T16:05:00+00:00").timestamp()
        engine = AmazonFbmOrders(self.client, ReportAccess(), clock=lambda: now)
        self.client.post_json.return_value = list_page()
        for selection in ({"sid": SHOP}, {}):
            with self.subTest(selection=selection):
                data = engine.call(MEMBER, {"action": "list", **selection}, lambda: {SHOP: "alpha us"})["data"]
                self.assertEqual((data["start_time"], data["end_time"]),
                                 ("2026-12-18 00:00:00", "2026-12-18 23:59:59"))
                self.assertEqual(dict(self.client.post_json.call_args.args[1]), {
                    "sid": str(SHOP), "page": 1, "length": 20,
                    "start_time": "2026-12-18 00:00:00", "end_time": "2026-12-18 23:59:59",
                })

    def test_list_requires_both_boundaries_when_user_supplies_time(self):
        self.enable()
        for selection in ({"sid": SHOP}, {}):
            for filters in ({"start_time": "2026-12-17"}, {"end_time": "2026-12-17"},
                            {"start_time": None, "end_time": None}):
                with self.subTest(selection=selection, filters=filters):
                    self.assertTrue(self.rpc({"action": "list", **selection, **filters})["isError"])
        self.client.post_json.assert_not_called()

    def test_default_time_window_stays_pinned_across_beijing_midnight(self):
        start = datetime.fromisoformat("2026-12-17T15:59:50+00:00").timestamp()
        for selection in ({"sid": SHOP}, {}):
            with self.subTest(selection=selection):
                now = start
                engine = AmazonFbmOrders(self.client, ReportAccess(), clock=lambda: now)
                first, second = list_page(), list_page()
                first["total"] = second["total"] = 2
                second["data"][0]["order_number"] = "103318489501696513"
                self.client.post_json.side_effect = [first, second]
                scope = lambda: {SHOP: "alpha us"}
                page = engine.call(MEMBER, {"action": "list", "length": 1, **selection}, scope)["data"]
                now += 30
                next_page = engine.call(MEMBER, {"action": "list", "cursor": page["next_cursor"], **selection}, scope)["data"]
                self.assertEqual((next_page["start_time"], next_page["end_time"]),
                                 ("2026-12-17 00:00:00", "2026-12-17 23:59:59"))
                self.assertEqual(self.client.post_json.call_args.args[1]["start_time"], next_page["start_time"])

    def test_store_revocation_after_send_or_during_limiter_wait(self):
        self.enable()
        real = LingxingOpenAPIClient(app_id="TEST_APP", app_secret="TEST_SECRET")
        self.app.service.client = real
        def revoke(*args, **kwargs):
            self.scope._snapshot = (self.now, {101: ()})
        with patch.object(real, "_build_public_query", return_value={"access_token": "TEST_TOKEN"}), \
             patch.object(real, "_apply_rate_limit", side_effect=revoke), \
             patch("lib.lingxing_openapi.client.urllib.request.urlopen") as transport:
            self.assertTrue(self.rpc(ARGS)["isError"])
            transport.assert_not_called()
        self.scope._snapshot = (self.now, {101: (SHOP,)})
        self.app.service.client = self.client
        def response(*args, **kwargs):
            revoke()
            return list_page()
        self.client.post_json.side_effect = response
        r = self.rpc(ARGS)
        self.assertTrue(r["isError"])
        self.assertNotIn(NUM, json.dumps(r))

    def test_refresh_confirms_unique_name_and_expiry(self):
        def upstream(endpoint):
            if endpoint == ACCOUNT_LIST:
                return {"data": [{"uid": 101, "status": 1, "seller": "Alpha US"}]}
            if endpoint == SELLER_LIST:
                return {"data": [{"sid": SHOP, "name": "Alpha US"}]}
            self.fail("unexpected endpoint")
        self.client.get_json.side_effect = upstream
        self.assertTrue(self.scope.refresh())
        self.assertEqual(self.scope.amazon_store_scope(MEMBER), {SHOP: "alpha us"})
        self.now += 900
        with self.assertRaises(LingxingConfigError):
            self.scope.amazon_store_scope(MEMBER)

    def test_audit_excludes_order_refs_and_business_metadata(self):
        self.enable()
        self.client.post_json.return_value = list_page()
        args = {"name": TOOL_NAME, "arguments": {**ARGS, "PRIVATE_ONLY": NUM}}
        body = json.dumps({"method": "tools/call", "params": args}).encode()
        event = build_audit_event(audit_id="test", auth_match=MEMBER, body=body, status=200, payload=self.rpc(ARGS),
                                  duration_ms=4, response_bytes=1024, delivered=True)
        self.assertEqual(event["tool"], TOOL_NAME)
        for value in (NUM, "PRIVATE_ONLY", "request_bytes", "response_bytes", "argument_keys"):
            self.assertNotIn(value, json.dumps(event))

    def test_loopback_mcp_http_list_to_detail_and_reference_isolation(self):
        log = io.StringIO()
        self.client.post_json.side_effect = [list_page(), detail()]
        with tempfile.TemporaryDirectory() as tmp:
            tokens = Path(tmp) / "tokens.json"
            tokens.write_text(json.dumps({"tokens": [
                {"id": member.token_id, "token": "synthetic-" + member.token_id, "status": "active",
                 "role": "operations", "lingxing_uid": member.lingxing_uid} for member in (MEMBER, OTHER)
            ]}))
            with patch.object(ERPScopeRefresh, "start"), create_http_server(
                "127.0.0.1", 0, app=self.app, tokens_file=str(tokens), audit_logger=MCPAuditLogger(stream=log, enabled=True),
            ) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()

                def rpc(method, member, arguments=None):
                    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=4)
                    try:
                        params = {"name": TOOL_NAME, "arguments": arguments} if arguments is not None else {}
                        conn.request("POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}),
                                     {"Content-Type": "application/json", "Authorization": "Bearer synthetic-" + member.token_id})
                        response = conn.getresponse()
                        self.assertEqual(response.status, 200)
                        return json.loads(response.read())["result"]
                    finally:
                        conn.close()

                try:
                    self.assertNotIn(TOOL_NAME, {t["name"] for t in rpc("tools/list", MEMBER)["tools"]})
                    self.enable()
                    self.assertIn(TOOL_NAME, {t["name"] for t in rpc("tools/list", MEMBER)["tools"]})
                    items = rpc("tools/call", MEMBER, ARGS)["structuredContent"]["data"]["items"]
                    ref = items[0]["order_ref"]
                    request = {"action": "detail", "sid": SHOP, "order_ref": ref}
                    self.assertTrue(rpc("tools/call", OTHER, request)["isError"])
                    out = rpc("tools/call", MEMBER, request)
                    self.assertFalse(out["isError"])
                    self.assertEqual(out["structuredContent"]["data"]["order_number"], NUM)
                    self.assertEqual(self.client.post_json.call_count, 2)
                finally:
                    server.shutdown()
                    thread.join(5)
        for value in (NUM, ref, "PRIVATE_ONLY", "synthetic-operator"):
            self.assertNotIn(value, log.getvalue())
