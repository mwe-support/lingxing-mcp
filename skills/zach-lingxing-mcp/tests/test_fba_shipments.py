import json
import unittest
from unittest.mock import Mock, patch

from lib.lingxing_openapi.auth import AuthMatch, AuthTokenRecord, BearerAuthConfig
from lib.lingxing_openapi.client import LingxingOpenAPIClient, PagedRows, TokenBundle
from lib.lingxing_openapi.errors import LingxingConfigError, LingxingRequestError
from lib.lingxing_openapi.fba_shipments import BOXES, LIST, RECEIPTS, STA_BOXES, STA_DETAIL, query_fba_shipments
from lib.lingxing_openapi.mcp import LingxingMCPApplication, process_http_request
from lib.lingxing_openapi.services import LingxingOpenAPIService


ARGS = {"sids": [2, 1], "start_date": "2026-11-01", "end_date": "2026-12-01"}
LEGACY = {
    "sid": 1, "shipment_id": "FBA1", "is_sta": 0, "ship_from_address": "private",
    "item_list": [{"msku": "MSKU-1", "quantity_shipped": "10", "quantity_received": 8}],
}
STA = {"sid": 2, "shipment_id": "FBA2", "is_sta": "1", "sta_shipment_id": "sh2", "item_list": []}


class FbaShipmentTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()

    def test_summary_pagination_and_official_parameter_mapping(self):
        self.client.post_json.return_value = {"data": {"list": [LEGACY]}, "total": 3}
        result = query_fba_shipments(self.client, {
            **ARGS, "shipment_statuses": ["RECEIVING", "CLOSED"],
            "updated_start_date": "2026-11-15", "updated_end_date": "2026-11-20", "limit": 1,
        })
        self.client.post_json.assert_called_once_with(LIST, {
            "sid": "1,2", "start_date": "2026-11-01", "end_date": "2026-12-01", "offset": 0, "length": 1,
            "shipment_status": "RECEIVING,CLOSED", "extra_date_field": "update",
            "start_extra_date": "2026-11-15", "end_extra_date": "2026-11-20",
        })
        self.assertEqual(result["meta"]["next_offset"], 1)
        self.assertEqual(result["data"][0]["quantity_difference"], 2)
        self.assertNotIn("items", result["data"][0])
        self.assertNotIn("logistics", result["data"][0])
        self.assertNotIn("ship_from_address", result["data"][0])

    def test_list_only_logistics_masks_addresses_and_maps_spd_tracking(self):
        row = {
            **LEGACY, "reference_id": "REF-1", "alpha_name": "Carrier method",
            "alpha_code": "CARRIER", "shipping_mode": "GROUND_SMALL_PARCEL",
            "shipping_solution": "USE_YOUR_OWN_CARRIER",
            "ship_from_address": {"city": "Austin", "state_or_province_code": "TX",
                                  "phone": "private", "address_line1": "private"},
            "ship_to_address": {"country_code": "US", "postal_code": "01234",
                                "city": {"email": "private"}, "doorplate": "private"},
            "tracking_number_list": [
                {"box_id": "BOX-1", "tractracking_numberkingNumber": "TRACK-1", "email": "private"},
                {"box_id": "BOX-2", "tracking_number": "TRACK-2"},
                {"box_id": "BOX-3", "tracking_number": ""},
            ],
        }
        self.client.post_json.return_value = {"data": {"list": [row]}, "total": 3}
        result = query_fba_shipments(self.client, {**ARGS, "include": ["logistics", "items"], "limit": 1})
        self.assertEqual(result["meta"]["next_offset"], 1)
        self.client.post_json.assert_called_once()
        self.assertEqual(self.client.post_json.call_args.args[0], LIST)
        self.client.paged_post_detailed.assert_not_called()
        shipment = result["data"][0]
        self.assertEqual(shipment["items"]["rows"][0]["quantity_difference"], 2)
        detail = shipment["logistics"]
        self.assertEqual(detail["amazon_reference_id"], "REF-1")
        self.assertEqual(detail["carrier_method_name"], "Carrier method")
        self.assertEqual(detail["ship_from"], {"city": "Austin", "state_or_province_code": "TX"})
        self.assertEqual(detail["ship_to"], {"country_code": "US", "postal_code": "01234"})
        self.assertEqual(detail["tracking"]["kind"], "small_parcel")
        self.assertEqual(detail["tracking"]["status"], "partial")
        self.assertEqual(detail["tracking"]["missing_box_count"], 1)
        self.assertEqual(detail["tracking"]["packages"]["rows"], [
            {"box_id": "BOX-1", "tracking_number": "TRACK-1"},
            {"box_id": "BOX-2", "tracking_number": "TRACK-2"},
        ])
        self.assertNotIn("private", json.dumps(result))

    def test_spd_merges_sta_and_list_tracks_without_hiding_conflicts(self):
        listing = {
            **STA, "shipping_mode": "GROUND_SMALL_PARCEL",
            "tracking_number_list": [
                {"box_id": "A", "tracking_number": "TRACK-1"},
                {"box_id": "B", "tracking_number": ""},
            ],
        }
        for conflict, expected_status in ((False, "available"), (True, "partial")):
            with self.subTest(conflict=conflict):
                sta_tracking = [
                    {"boxId": "A", "trackingNumber": "TRACK-1"},
                    {"boxId": "B", "trackingNumber": "TRACK-2"},
                ]
                if conflict:
                    sta_tracking.append({"boxId": "A", "trackingNumber": "TRACK-3"})
                self.client.post_json.reset_mock()
                self.client.post_json.side_effect = [
                    {"data": {"list": [listing]}, "total": 1},
                    {"data": {"shipmentList": [{
                        "shipmentConfirmationId": "FBA2", "sid": 2, "itemList": [],
                        "trackingNumberList": sta_tracking,
                    }]}},
                ]
                result = query_fba_shipments(self.client, {
                    **ARGS, "shipment_ids": ["FBA2"], "include": ["sta_detail"],
                })
                tracking = result["data"][0]["logistics"]["tracking"]
                self.assertEqual(tracking["status"], expected_status)
                self.assertEqual(tracking["missing_box_count"], 0)
                self.assertEqual(tracking["conflicting_box_count"], int(conflict))
                self.assertEqual(tracking["packages"]["rows"], [
                    {"box_id": row["boxId"], "tracking_number": row["trackingNumber"]} for row in sta_tracking
                ])
                self.assertEqual([call.args[0] for call in self.client.post_json.call_args_list], [LIST, STA_DETAIL])

    def test_spd_distinguishes_missing_sta_tracking_from_not_queried(self):
        for sta_fields in ({}, {"trackingNumberList": None}, {"trackingNumberList": []}):
            for listed in (False, True):
                with self.subTest(sta_fields=sta_fields, listed=listed):
                    listing = [{"box_id": "A", "tracking_number": "TRACK-1"}] if listed else []
                    self.client.post_json.side_effect = [
                        {"data": {"list": [{**STA, "shipping_mode": "GROUND_SMALL_PARCEL",
                                            "tracking_number_list": listing}]}, "total": 1},
                        {"data": {"shipmentList": [{
                            "shipmentConfirmationId": "FBA2", "sid": 2, "itemList": [], **sta_fields,
                        }]}},
                    ]
                    result = query_fba_shipments(self.client, {
                        **ARGS, "shipment_ids": ["FBA2"], "include": ["sta_detail"],
                    })
                    tracking = result["data"][0]["logistics"]["tracking"]
                    if sta_fields.get("trackingNumberList") == []:
                        self.assertEqual(tracking["status"], "available" if listed else "no_data")
                    else:
                        self.assertEqual(tracking["status"], "partial" if listed else "unavailable")

    def test_ltl_uses_existing_sta_lookup_and_keeps_signed_sku_difference(self):
        row = {
            **STA, "reference_id": "LIST-ARN", "alpha_name": "LTL method", "shipping_mode": "FREIGHT_LTL",
            "bill_of_lading_number": "BOL-1", "freight_bill_number": "PRO-1",
            "tracking_number_list": [{"box_id": "BOX-1", "trackingNumber": "unrelated parcel number"}],
            "item_list": [
                {"msku": "MSKU-1", "quantity_shipped": 2, "quantity_received": 3},
                {"msku": "MSKU-2", "quantity_shipped": 5},
            ],
        }
        sta = {
            "shipmentConfirmationId": "FBA2", "sid": 2, "itemList": [],
            "amazonReferenceId": "STA-ARN", "pickUpId": "PICKUP-1", "shippingMode": "FREIGHT_LTL",
        }
        self.client.post_json.side_effect = [
            {"data": {"list": [row]}, "total": 1}, {"data": {"shipmentList": [sta]}},
        ]
        result = query_fba_shipments(self.client, {
            **ARGS, "shipment_ids": ["FBA2"], "include": ["items", "sta_detail"],
        })
        shipment = result["data"][0]
        self.assertEqual([r["quantity_difference"] for r in shipment["items"]["rows"]], [-1, None])
        self.assertEqual(shipment["logistics"]["amazon_reference_id"], "STA-ARN")
        self.assertEqual(shipment["logistics"]["tracking"], {
            "kind": "freight", "status": "available", "bill_of_lading_number": "BOL-1",
            "pro_number": "PRO-1", "pickup_id": "PICKUP-1", "pickup_status": "available",
        })
        self.assertEqual([call.args[0] for call in self.client.post_json.call_args_list], [LIST, STA_DETAIL])

    def test_empty_and_unavailable_tracking_stay_distinct(self):
        for source, tracking_status in (([], "no_data"), ({}, "unavailable"), (None, "unavailable"),
                                        ([{"box_id": "A", "tracking_number": {}}], "unavailable")):
            with self.subTest(source=source):
                row = {**LEGACY, "shipping_mode": "GROUND_SMALL_PARCEL", "tracking_number_list": source}
                self.client.post_json.return_value = {"data": {"list": [row]}, "total": 1}
                result = query_fba_shipments(self.client, {**ARGS, "include": ["logistics"]})
                tracking = result["data"][0]["logistics"]["tracking"]
                self.assertEqual(tracking["status"], tracking_status)
                self.assertEqual(tracking["packages"]["rows"] if tracking["packages"] else None,
                                 [] if tracking_status == "no_data" else None)
        self.client.post_json.side_effect = [
            {"data": {"list": [{**STA, "shipping_mode": "GROUND_SMALL_PARCEL", "tracking_number_list": []}]}, "total": 1},
            LingxingRequestError("private"),
        ]
        result = query_fba_shipments(self.client, {**ARGS, "shipment_ids": ["FBA2"], "include": ["sta_detail"]})
        self.assertEqual(result["data"][0]["logistics"]["tracking"]["status"], "unavailable")
        for sta_state, expected in (("not_queried", "not_queried"), ("success", "no_data"), ("failed", "unavailable")):
            with self.subTest(sta_state=sta_state):
                row = {**STA, "shipping_mode": "FREIGHT_LTL", "reference_id": "LIST-ARN"}
                sta_result = (
                    LingxingRequestError("private") if sta_state == "failed" else
                    {"data": {"shipmentList": [{"shipmentConfirmationId": "FBA2", "sid": 2, "itemList": []}]}}
                )
                self.client.post_json.side_effect = [{"data": {"list": [row]}, "total": 1}, sta_result]
                include = ["logistics"] if sta_state == "not_queried" else ["sta_detail"]
                result = query_fba_shipments(self.client, {**ARGS, "shipment_ids": ["FBA2"], "include": include})
                detail = result["data"][0]["logistics"]
                self.assertEqual(detail["amazon_reference_id"], "LIST-ARN")
                self.assertEqual(detail["tracking"]["status"], "no_data")
                self.assertEqual(detail["tracking"]["pickup_status"], expected)
                self.assertIsNone(detail["tracking"]["pickup_id"])

    def test_selects_box_api_and_joins_only_verified_receipts(self):
        self.client.post_json.side_effect = [
            {"data": {"list": [LEGACY, STA]}, "total": 2},
            {"data": {"box_list": [{"box_num": 2, "box_mskus": [{"msku": "MSKU-1"}]}]}},
            {"data": {"shipmentList": [{"shipmentConfirmationId": "FBA2", "sid": 2,
                                       "sendAddress": {"email": "private"}, "itemList": [{"quantity": 2}]}]}},
            {"data": {"shipmentList": [{"shipmentId": "other", "shipmentPackingList": []},
                                       {"shipmentId": "sh2", "palletList": [],
                                        "shipmentPackingList": [{"boxId": None, "localBoxId": "box2", "productList": []}]}]}},
        ]
        first = {"fba_shipment_id": "FBA1", "sid": 1, "quantity": 8, "unique_md5": "key", "unique_index": 1}
        adjustment = {**first, "quantity": -1, "unique_index": 2}
        sibling = {**first, "fba_shipment_id": "sibling", "quantity": 99}
        self.client.paged_post_detailed.side_effect = [
            PagedRows([first, first, adjustment, sibling], 1, 4),
            PagedRows([], 1, 0),
        ]
        result = query_fba_shipments(self.client, {
            **ARGS, "shipment_ids": ["FBA1", "FBA2"], "include": ["items", "sta_detail", "boxes", "receipts"],
        })
        legacy, sta = result["data"]
        self.assertEqual(legacy["quantity_received"], 8)
        self.assertEqual(legacy["receipts"]["net_received"], 7)
        self.assertEqual(legacy["receipts"]["count"], 2)
        self.assertEqual(sta["receipts"], {"rows": [], "count": 0, "truncated": False, "net_received": None})
        self.assertEqual(sta["boxes"]["rows"][0]["localBoxId"], "box2")
        self.assertIsNone(sta["boxes"]["rows"][0]["boxId"])
        self.assertNotIn("sendAddress", json.dumps(result))
        self.assertEqual([call.args[0] for call in self.client.post_json.call_args_list],
                         [LIST, BOXES, STA_DETAIL, STA_BOXES])
        self.client.paged_post_detailed.assert_any_call(
            RECEIPTS, {"sid": 1, "fba_shipment_id": ["FBA1"]}, page_size=100, strict_data_list=True,
        )
        self.assertEqual(result["warnings"][0]["status"], "not_applicable")

    def test_store_mismatch_fails_before_expanding(self):
        self.client.post_json.return_value = {"data": {"list": [{**LEGACY, "sid": 9}]}, "total": 1}
        with self.assertRaises(LingxingRequestError):
            query_fba_shipments(self.client, {**ARGS, "shipment_ids": ["FBA1"], "include": ["boxes"]})
        self.assertEqual(self.client.post_json.call_count, 1)

    def test_ambiguous_non_sta_shipment_does_not_query_boxes_or_receipts(self):
        self.client.post_json.return_value = {
            "data": {"list": [LEGACY, {**LEGACY, "sid": 2}]}, "total": 2,
        }
        result = query_fba_shipments(self.client, {**ARGS, "shipment_ids": ["FBA1"], "include": ["boxes", "receipts"]})
        self.assertEqual(len(result["warnings"]), 4)
        self.assertTrue(all(warning["status"] == "ambiguous_shipment_id" for warning in result["warnings"]))
        self.assertTrue(all(row["boxes"] is None and row["receipts"] is None for row in result["data"]))
        self.assertEqual(self.client.post_json.call_count, 1)
        self.client.paged_post_detailed.assert_not_called()

    def test_failed_optional_enrichment_keeps_summary_without_raw_errors(self):
        self.client.post_json.side_effect = [
            {"data": {"list": [LEGACY]}, "total": 1},
            LingxingRequestError("private box message", code=102),
        ]
        self.client.paged_post_detailed.side_effect = ValueError("private receipt total")
        result = query_fba_shipments(self.client, {**ARGS, "shipment_ids": ["FBA1"], "include": ["boxes", "receipts"]})
        self.assertEqual(result["data"][0]["quantity_received"], 8)
        self.assertIsNone(result["data"][0]["boxes"])
        self.assertIsNone(result["data"][0]["receipts"])
        self.assertEqual([notice["status"] for notice in result["warnings"]], ["unavailable", "invalid_response"])
        self.assertEqual(result["warnings"][0]["code"], 102)
        self.assertNotIn("private", json.dumps(result))

    def test_missing_product_data_differs_from_empty_and_discards_nested_fields(self):
        malformed = {**LEGACY, "item_list": {}, "shipment_name": {"email": "private-name"}}
        empty = {**LEGACY, "shipment_id": "FBA3", "item_list": []}
        nested = {**STA, "sta_shipment_id": {"email": "private-id"},
                  "item_list": [{"msku": {"email": "private-item"}, "quantity_shipped": 2}]}
        self.client.post_json.side_effect = [
            {"data": {"list": [malformed, empty, nested]}, "total": 3},
            {"data": {"shipmentList": [{"shipmentConfirmationId": "FBA2", "sid": 2, "itemList": None}]}},
        ]
        result = query_fba_shipments(self.client, {
            **ARGS, "shipment_ids": ["FBA1", "FBA2", "FBA3"], "include": ["items", "sta_detail"],
        })
        malformed, empty, nested = result["data"]
        self.assertIsNone(malformed["item_count"])
        self.assertIsNone(malformed["items"])
        self.assertEqual(empty["items"]["rows"], [])
        self.assertEqual(empty["item_count"], 0)
        self.assertEqual(nested["items"]["rows"], [{"quantity_shipped": 2, "quantity_difference": None}])
        self.assertIsNone(nested["sta_detail"])
        self.assertNotIn("private", json.dumps(result))

    def test_scoped_partial_shipment_response_uses_safe_diagnostic_codes(self):
        app = LingxingMCPApplication(service=LingxingOpenAPIService(client=self.client))
        auth = BearerAuthConfig(None, None, (AuthTokenRecord(
            "fixture-operator", "fixture-token", "", "active", "", "", role="operations",
            lingxing_uid=11, allowed_sids=(1,),
        ),))
        for code, expected in (
            (102, 102), ("429", "429"), ("local_rate_limit_timeout", "local_rate_limit_timeout"),
            ("opaque_unknown_code_fixture", None), (987654321, None),
        ):
            with self.subTest(code=code):
                self.client.post_json.side_effect = [
                    {"data": {"list": [LEGACY]}, "total": 1},
                    LingxingRequestError(
                        "opaque-message-fixture", code=code,
                        endpoint="https://example.invalid/report?signature=opaque-url-fixture",
                        details={"payload": "opaque-detail-fixture"},
                    ),
                ]
                status, response = process_http_request(
                    app, auth=auth, method="POST", path="/mcp", headers={"Authorization": "Bearer fixture-token"},
                    body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                        "name": "lingxing_fba_shipments",
                        "arguments": {**ARGS, "sids": [1], "shipment_ids": ["FBA1"], "include": ["items", "boxes"]},
                    }}).encode(),
                )
                self.assertEqual(status, 200)
                self.assertFalse(response["result"]["isError"])
                result = response["result"]["structuredContent"]
                shipment = result["data"][0]
                self.assertEqual(shipment["quantity_received"], 8)
                self.assertEqual(shipment["items"]["rows"][0]["msku"], "MSKU-1")
                self.assertIsNone(shipment["boxes"])
                warning = result["warnings"][0]
                self.assertEqual(warning["status"], "unavailable")
                if expected is None:
                    self.assertNotIn("code", warning)
                    self.assertNotIn(str(code), json.dumps(response))
                else:
                    self.assertEqual(warning["code"], expected)
                for marker in ("opaque-message-fixture", "opaque-url-fixture", "opaque-detail-fixture"):
                    self.assertNotIn(marker, json.dumps(response))

    def test_invalid_sta_box_items_and_pallets_are_not_treated_as_empty(self):
        for items, pallets in (({}, []), ([], {}), (None, []), ([], [])):
            with self.subTest(items=items, pallets=pallets):
                self.client.post_json.side_effect = [
                    {"data": {"list": [STA]}, "total": 1},
                    {"data": {"shipmentList": [{
                        "shipmentId": "sh2", "shipmentPackingList": [{"productList": items}],
                        "palletList": pallets,
                    }]}},
                ]
                result = query_fba_shipments(self.client, {
                    **ARGS, "shipment_ids": ["FBA2"], "include": ["boxes"],
                })
                if items == [] and pallets == []:
                    self.assertEqual(result["data"][0]["boxes"]["rows"][0]["items"]["rows"], [])
                    self.assertEqual(result["warnings"], [])
                else:
                    self.assertIsNone(result["data"][0]["boxes"])
                    self.assertEqual(result["warnings"][0]["status"], "unavailable")

    def test_receipts_use_strict_page_shape(self):
        client = LingxingOpenAPIClient(app_id="1234567890123456", app_secret="test-only")
        for data in ({}, None, []):
            with self.subTest(data=data), patch.object(client, "post_json", side_effect=[
                {"data": {"list": [LEGACY]}, "total": 1}, {"data": data, "total": 0},
            ]):
                result = query_fba_shipments(client, {
                    **ARGS, "shipment_ids": ["FBA1"], "include": ["receipts"],
                })
                self.assertEqual(result["data"][0]["quantity_received"], 8)
                if data == []:
                    self.assertEqual(result["data"][0]["receipts"]["rows"], [])
                    self.assertEqual(result["warnings"], [])
                else:
                    self.assertIsNone(result["data"][0]["receipts"])
                    self.assertEqual(result["warnings"][0]["section"], "receipts")

    def test_read_timeout_keeps_shipment_summary(self):
        client = LingxingOpenAPIClient(app_id="1234567890123456", app_secret="test-only")
        listing = Mock()
        listing.__enter__ = Mock(return_value=listing)
        listing.__exit__ = Mock(return_value=False)
        listing.read.return_value = json.dumps({"code": 0, "data": {"list": [LEGACY]}, "total": 1}).encode()
        listing.info.return_value = {}
        listing.geturl.return_value = "https://example.invalid"
        receipts = Mock()
        receipts.__enter__ = Mock(return_value=receipts)
        receipts.__exit__ = Mock(return_value=False)
        receipts.read.side_effect = TimeoutError("private timeout detail")
        with (
            patch.object(client, "ensure_access_token", return_value=TokenBundle("test", "test", 0)),
            patch.object(client, "_apply_rate_limit"),
            patch("lib.lingxing_openapi.client.generate_sign", return_value="test-signature"),
            patch("lib.lingxing_openapi.client.urllib.request.urlopen", side_effect=[listing, receipts]),
        ):
            result = query_fba_shipments(client, {
                **ARGS, "shipment_ids": ["FBA1"], "include": ["receipts"],
            })
        self.assertEqual(result["data"][0]["quantity_received"], 8)
        self.assertIsNone(result["data"][0]["receipts"])
        self.assertEqual(result["warnings"][0]["status"], "unavailable")
        self.assertNotIn("private", json.dumps(result))

    def test_validates_bounds_before_request(self):
        for invalid in (
            {"sids": [True]}, {"end_date": "2026-02-30"}, {"limit": 101}, {"offset": -1},
            {"include": ["boxes"]}, {"updated_start_date": "2026-11-05"},
            {"shipment_ids": ["FBA1,FBA2"]}, {"shipment_statuses": ["UNKNOWN"]},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(LingxingConfigError):
                query_fba_shipments(self.client, {**ARGS, **invalid})
        self.client.post_json.assert_not_called()

    def test_operations_scope_applies_to_fba_shipments(self):
        with patch.dict("os.environ", {"LINGXING_MCP_ROLE_TOOLS": '{"operations":["lingxing_fba_shipments"]}'}):
            app = LingxingMCPApplication(service=LingxingOpenAPIService(client=self.client))
        operator = AuthMatch("multi", "test", "operator", "operations", lingxing_uid=1, allowed_sids=(1,))
        self.assertIn("lingxing_fba_shipments", {tool["name"] for tool in app.list_tools(operator)})
        with self.assertRaises(LingxingConfigError):
            app.call_tool("lingxing_fba_shipments", ARGS, operator)
        self.client.post_json.assert_not_called()
        self.client.post_json.return_value = {"data": {"list": [LEGACY]}, "total": 1}
        result = app.call_tool("lingxing_fba_shipments", {**ARGS, "sids": [1]}, operator)
        self.assertEqual(result["data"][0]["sid"], 1)
