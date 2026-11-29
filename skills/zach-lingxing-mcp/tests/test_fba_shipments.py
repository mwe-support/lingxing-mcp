import json
import unittest
from unittest.mock import Mock, patch

from lib.lingxing_openapi.auth import AuthMatch
from lib.lingxing_openapi.client import LingxingOpenAPIClient, PagedRows, TokenBundle
from lib.lingxing_openapi.errors import LingxingConfigError, LingxingRequestError
from lib.lingxing_openapi.fba_shipments import BOXES, LIST, RECEIPTS, STA_BOXES, STA_DETAIL, query_fba_shipments
from lib.lingxing_openapi.mcp import LingxingMCPApplication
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
        self.assertNotIn("ship_from_address", result["data"][0])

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
        self.assertEqual(nested["items"]["rows"], [{"quantity_shipped": 2}])
        self.assertIsNone(nested["sta_detail"])
        self.assertNotIn("private", json.dumps(result))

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

    def test_restricted_role_cannot_override_access(self):
        with patch.dict("os.environ", {"LINGXING_MCP_ROLE_TOOLS": '{"restricted_operations":["lingxing_fba_shipments"]}'}):
            app = LingxingMCPApplication(service=LingxingOpenAPIService(client=self.client))
        restricted = AuthMatch("multi", "test", "restricted", "restricted_operations", lingxing_uid=1, allowed_sids=(1,))
        self.assertNotIn("lingxing_fba_shipments", {tool["name"] for tool in app.list_tools(restricted)})
        with self.assertRaises(LingxingConfigError):
            app.call_tool("lingxing_fba_shipments", ARGS, restricted)
        self.client.post_json.assert_not_called()
