from __future__ import annotations

import gzip
import io
import json
import sys
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit


ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib.lingxing_openapi import (  # noqa: E402
    LingxingClientError,
    LingxingOpenAPIClient,
    LingxingRequestError,
    LingxingTransportError,
    RawResponse,
    TokenBundle,
    build_sign_payload,
    extract_path_value,
    generate_sign,
    hint_for_business_error,
)
from lib.lingxing_openapi.client import openapi_request_budget  # noqa: E402


class StubClient(LingxingOpenAPIClient):
    def __init__(self) -> None:
        super().__init__(
            app_id="1234567890123456",
            app_secret="demo-secret",
            token_cache_file=ROOT / "runtime" / "tests" / "token_cache.json",
            base_url="https://example.com",
        )
        self.last_request = None
        self.page_responses: list[dict] = []
        self.request_bodies: list[dict] = []

    def _build_public_query(self, business_params: dict) -> dict[str, str]:  # noqa: ANN001
        return {
            "access_token": "token-123",
            "app_key": self.app_id,
            "timestamp": "1700000000",
            "sign": "signed",
        }

    def _request(self, request, *, endpoint: str) -> dict:  # noqa: ANN001
        self.last_request = request
        if request.data:
            self.request_bodies.append(json.loads(request.data.decode("utf-8")))
        if self.page_responses:
            return self.page_responses.pop(0)
        return {"code": 0, "data": []}


class LingxingClientTests(unittest.TestCase):
    def test_strict_offset_pagination_requires_complete_consistent_pages(self) -> None:
        valid = [{"code": 0, "data": [{"id": 1}, {"id": 2}], "total": 3},
                 {"code": 0, "data": [{"id": 3}], "total": 3}]
        client = StubClient()
        client.page_responses = valid[:]
        with patch.object(client, "_apply_rate_limit"):
            page = client.paged_post_detailed("/fixture", {}, page_size=2, strict_offset_max_pages=2)
        self.assertEqual([row["id"] for row in page.rows], [1, 2, 3])
        for bad, requests in (
            ([{"code": 0, "data": [{"id": 1}]}], 1),
            ([{"code": 0, "data": None, "total": 0}], 1),
            ([{"code": 0, "data": [{"id": 1}], "total": 5}], 1),
            ([valid[0], {"code": 0, "data": [], "total": 3}], 2),
            ([valid[0], {"code": 0, "data": [{"id": 3}], "total": 4}], 2),
            ([valid[0], {"code": 0, "data": [{"id": 1}], "total": 3}], 2),
        ):
            with self.subTest(bad=bad):
                client = StubClient()
                client.page_responses = bad[:]
                with patch.object(client, "_apply_rate_limit"), self.assertRaises(LingxingRequestError):
                    client.paged_post_detailed("/fixture", {}, page_size=2, strict_offset_max_pages=2)
                self.assertEqual(len(client.request_bodies), requests)

    def test_request_budget_caps_transport_timeout_and_rejects_late_response(self) -> None:
        client = StubClient()
        request = urllib.request.Request("https://example.invalid/fixture")
        with patch("lib.lingxing_openapi.client.time.monotonic", side_effect=[10, 10, 13]), patch(
            "lib.lingxing_openapi.client.urllib.request.urlopen",
        ) as send:
            with openapi_request_budget(2), self.assertRaises(LingxingRequestError) as cm:
                client._request_bytes(request, endpoint="/fixture")
        send.assert_called_once_with(request, timeout=2)
        self.assertEqual(cm.exception.code, "request_budget_exceeded")

    def test_http_throttle_preserves_retry_after_without_refresh_fallback(self) -> None:
        client = StubClient()
        request = urllib.request.Request("https://example.invalid/rate-limit-fixture")
        upstream = urllib.error.HTTPError(request.full_url, 429, "fixture", {"Retry-After": "1200"}, io.BytesIO(b""))
        with patch.dict("os.environ", {"LINGXING_OPENAPI_RATE_LIMIT_ENABLED": "1", "LINGXING_OPENAPI_RATE_LIMIT_WAIT_TIMEOUT": "0"}):
            with patch("lib.lingxing_openapi.client.urllib.request.urlopen", side_effect=upstream) as send:
                with self.assertRaises(LingxingTransportError) as cm:
                    client._request_bytes(request, endpoint="/rate-limit-fixture")
                with self.assertRaises(LingxingRequestError):
                    client._request_bytes(request, endpoint="/rate-limit-fixture")
                send.assert_called_once()
            with self.assertRaises(LingxingRequestError) as rate_error:
                client._apply_rate_limit("/rate-limit-fixture")
            self.assertEqual(rate_error.exception.code, "local_rate_limit_timeout")
        self.assertEqual(cm.exception.details["retry_after_seconds"], 1200)
        for error in (cm.exception, rate_error.exception, LingxingRequestError("fixture", code="request_budget_exceeded")):
            with self.subTest(code=error.code), patch.object(
                client, "get_cached_token", return_value=TokenBundle("old", "refresh", 1),
            ), patch.object(client, "refresh_access_token", side_effect=error), patch.object(client, "fetch_access_token") as fetch:
                with self.assertRaises(LingxingClientError):
                    client.ensure_access_token()
                fetch.assert_not_called()

    def test_ad_catalog_budget_never_acquires_or_refreshes_token(self) -> None:
        client = StubClient()
        with patch.object(client, "get_cached_token", return_value=TokenBundle("expired", "refresh", 1)), patch.object(
            client, "fetch_access_token",
        ) as fetch, patch.object(client, "refresh_access_token") as refresh, openapi_request_budget(60, cached_token_only=True):
            with self.assertRaises(LingxingRequestError) as cm:
                client.ensure_access_token()
        self.assertEqual(cm.exception.code, "ad_scope_token_pending")
        fetch.assert_not_called()
        refresh.assert_not_called()

    def test_build_sign_payload_skips_empty_string_but_keeps_null(self) -> None:
        payload = build_sign_payload(
            {
                "name": "kobe",
                "empty": "",
                "none_field": None,
                "list_field": [1, 2],
            }
        )
        self.assertEqual(payload, 'list_field=[1,2]&name=kobe&none_field=null')

    def test_build_sign_payload_stringifies_nested_json(self) -> None:
        payload = build_sign_payload(
            {
                "offset": 0,
                "filters": {
                    "status": [1, 2],
                    "keyword": "deal",
                },
            }
        )
        self.assertEqual(payload, 'filters={"status":[1,2],"keyword":"deal"}&offset=0')

    def test_generate_sign_is_stable(self) -> None:
        params = {
            "access_token": "token-123",
            "app_key": "demo-app-key-123",
            "timestamp": "1720429074",
            "offset": 0,
            "length": 100,
        }
        sign = generate_sign(params, "demo-app-key-123")
        self.assertEqual(sign, "KC77jyLYZjZe0yprCYzwCH7fEQMPz/eTmAE+7zVo5SYRi5DRRHDUOBlFHu41v2If")

    def test_hint_for_403_mentions_auth_and_ip(self) -> None:
        hint = hint_for_business_error(403, "授权失效，请更新授权有效期或检查权限", "/erp/sc/data/seller/lists")
        self.assertIn("授权有效期", hint or "")
        self.assertIn("IP", hint or "")

    def test_extract_path_value_supports_nested_paths(self) -> None:
        payload = {"data": {"records": [{"asin": "B0TEST"}]}}
        self.assertEqual(extract_path_value(payload, "data.records"), [{"asin": "B0TEST"}])
        self.assertIsNone(extract_path_value(payload, "data.total"))

    def test_post_json_merges_extra_headers(self) -> None:
        client = StubClient()
        client.post_json("/pb/openapi/newad/demo", {"sid": 1}, extra_headers={"X-API-VERSION": "2"})
        header_items = dict(client.last_request.header_items())
        self.assertEqual(header_items["Content-type"], "application/json")
        self.assertEqual(header_items["X-api-version"], "2")

    def test_business_requests_use_bearer_and_preserve_signing(self) -> None:
        business_params = {"sid": 1, "offset": 0, "filters": {"status": [1, 2]}, "empty": "", "none": None}
        for method in ("get_json", "post_json"):
            with self.subTest(method=method):
                client = StubClient()
                params = dict(business_params)
                if method == "get_json":
                    params["access_token"] = "stale-query-token"
                with (
                    patch.object(StubClient, "_build_public_query", LingxingOpenAPIClient._build_public_query),
                    patch.object(client, "ensure_access_token", return_value=TokenBundle("token-123", "refresh-123", 1800000000)) as token_getter,
                    patch("lib.lingxing_openapi.client.time.time", return_value=1700000000),
                    patch("lib.lingxing_openapi.client.generate_sign", wraps=generate_sign) as signer,
                ):
                    getattr(client, method)("/probe", params)
                request = client.last_request
                query = parse_qs(urlsplit(request.full_url).query, keep_blank_values=True)
                self.assertNotIn("access_token", query)
                self.assertEqual(request.get_header("Authorization"), "Bearer token-123")
                signed_params = {**business_params, "access_token": "token-123", "app_key": client.app_id, "timestamp": "1700000000"}
                signer.assert_called_once_with(signed_params, client.app_id)
                token_getter.assert_called_once_with()
                self.assertEqual(query["sign"], [generate_sign(signed_params, client.app_id)])
                self.assertEqual(query["app_key"], [client.app_id])
                self.assertEqual(query["timestamp"], ["1700000000"])
                if method == "post_json":
                    self.assertEqual(json.loads(request.data), business_params)
                else:
                    self.assertEqual(query["sid"], ["1"])
                    self.assertEqual(query["offset"], ["0"])
                    self.assertEqual(json.loads(query["filters"][0]), business_params["filters"])
                    self.assertEqual(params["access_token"], "stale-query-token")

    def test_post_json_extra_headers_cannot_override_bearer(self) -> None:
        for header_name in ("Authorization", "authorization", "AUTHORIZATION"):
            with self.subTest(header_name=header_name):
                client = StubClient()
                client.post_json("/probe", {}, extra_headers={header_name: "Bearer stale", "X-API-VERSION": "2"})
                headers = client.last_request.header_items()
                self.assertEqual([value for key, value in headers if key.lower() == "authorization"], ["Bearer token-123"])
                self.assertEqual(client.last_request.get_header("X-api-version"), "2")

    def test_token_endpoints_keep_multipart_authentication(self) -> None:
        for method, args, field in (("fetch_access_token", [], b'appSecret'), ("refresh_access_token", ["refresh-123"], b'refreshToken')):
            with self.subTest(method=method):
                client = StubClient()
                payload = {"code": 0, "data": {"access_token": "token-123", "refresh_token": "refresh-123", "expires_in": 3600}}
                with patch.object(client, "_write_token_cache"), patch.object(client, "_request", return_value=payload) as requester, patch.object(client, "_apply_rate_limit") as limiter:
                    getattr(client, method)(*args)
                request = requester.call_args.args[0]
                limiter.assert_called_once_with("/api/auth-server/oauth/access-token" if method == "fetch_access_token" else "/api/auth-server/oauth/refresh")
                self.assertIsNone(request.get_header("Authorization"))
                self.assertEqual(urlsplit(request.full_url).query, "")
                self.assertTrue(request.get_header("Content-type").startswith("multipart/form-data;"))
                self.assertIn(field, request.data)

    def test_paged_post_detailed_supports_nested_offset_pagination(self) -> None:
        client = StubClient()
        client.page_responses = [
            {"code": 0, "data": {"records": [{"id": 1}, {"id": 2}], "total": 3}},
            {"code": 0, "data": {"records": [{"id": 3}], "total": 3}},
        ]
        page = client.paged_post_detailed(
            "/bd/profit/statistics/open/seller/list",
            {"sid": 1, "offset": 0, "length": 2},
            page_size=2,
            data_path="data.records",
            total_path="data.total",
        )
        self.assertEqual([row["id"] for row in page.rows], [1, 2, 3])
        self.assertEqual(page.page_count, 2)
        self.assertEqual(page.total, 3)

    def test_paged_post_detailed_supports_next_token_pagination(self) -> None:
        client = StubClient()
        client.page_responses = [
            {"code": 0, "data": [{"id": 1}], "next_token": "page-2"},
            {"code": 0, "data": [{"id": 2}], "next_token": ""},
        ]
        page = client.paged_post_detailed(
            "/pb/openapi/newad/spCampaigns",
            {"sid": 1},
            page_size=100,
            pagination_mode="next_token",
        )
        self.assertEqual([row["id"] for row in page.rows], [1, 2])
        self.assertEqual(page.page_count, 2)
        self.assertIsNone(page.next_token)

    def test_paged_post_detailed_supports_page_number_pagination(self) -> None:
        client = StubClient()
        client.page_responses = [
            {"code": 0, "data": [{"id": 1}, {"id": 2}], "total": 3},
            {"code": 0, "data": [{"id": 3}], "total": 3},
        ]
        page = client.paged_post_detailed(
            "/erp/sc/routing/wms/order/wmsOrderList",
            {"page": 1, "page_size": 2},
            page_size=2,
            pagination_mode="page",
        )

        self.assertEqual([row["id"] for row in page.rows], [1, 2, 3])
        self.assertEqual(page.page_count, 2)
        self.assertEqual(page.total, 3)
        self.assertEqual(client.request_bodies, [
            {"page": 1, "page_size": 2},
            {"page": 2, "page_size": 2},
        ])

    def test_pagination_without_total_continues_after_full_page(self) -> None:
        for mode in ("offset", "page"):
            with self.subTest(mode=mode):
                client = StubClient()
                client.page_responses = [
                    {"code": 0, "data": [{"id": 1}, {"id": 2}]},
                    {"code": 0, "data": [{"id": 3}]},
                ]
                with patch.object(client, "_apply_rate_limit"):
                    result = client.paged_post_detailed("/probe", {}, page_size=2, pagination_mode=mode)
                self.assertEqual([row["id"] for row in result.rows], [1, 2, 3])
                self.assertEqual(result.page_count, 2)
                self.assertIsNone(result.total)
                key = "offset" if mode == "offset" else "page"
                self.assertEqual([body[key] for body in client.request_bodies], [0, 2] if mode == "offset" else [1, 2])

    def test_cursor_pagination_omits_offset_and_rejects_repeated_cursor(self) -> None:
        client = StubClient()
        client.page_responses = [
            {"code": 0, "data": [{"id": 1}], "next_token": "cursor-a"},
            {"code": 0, "data": [{"id": 2}], "next_token": "cursor-a"},
        ]
        with patch.object(client, "_apply_rate_limit"), self.assertRaises(LingxingRequestError):
            client.paged_post_detailed("/probe", {"offset": 0}, page_size=1, pagination_mode="next_token")
        self.assertEqual(len(client.request_bodies), 2)
        self.assertTrue(all("offset" not in body for body in client.request_bodies))
        self.assertEqual(client.request_bodies[1]["next_token"], "cursor-a")

    def test_cursor_pagination_rejects_early_end_with_known_total(self) -> None:
        client = StubClient()
        client.page_responses = [{"code": 0, "data": [{"id": 1}], "total": 2}]
        with patch.object(client, "_apply_rate_limit"), self.assertRaises(LingxingRequestError):
            client.paged_post_detailed("/probe", {}, page_size=1, pagination_mode="next_token")

    def test_parse_download_response_handles_gzip_csv(self) -> None:
        client = StubClient()
        csv_bytes = "asin,clicks\nB0TEST,3\n".encode("utf-8")
        raw_response = RawResponse(
            body=gzip.compress(csv_bytes),
            headers={"Content-Type": "text/csv", "Content-Encoding": "gzip"},
            final_url="https://example.com/report.csv.gz",
        )
        downloaded = client._parse_download_response("https://example.com/report.csv.gz", raw_response)
        self.assertEqual(downloaded.parsed_format, "gzip")
        self.assertEqual(downloaded.data[0]["asin"], "B0TEST")
        self.assertEqual(downloaded.data[0]["clicks"], "3")

    def test_parse_download_response_handles_zip_tsv(self) -> None:
        client = StubClient()
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("report.tsv", "asin\torders\nB0ZIP\t7\n")
        raw_response = RawResponse(
            body=buffer.getvalue(),
            headers={"Content-Type": "application/zip"},
            final_url="https://example.com/report.zip",
        )
        downloaded = client._parse_download_response("https://example.com/report.zip", raw_response)
        self.assertEqual(downloaded.parsed_format, "zip")
        self.assertEqual(downloaded.data[0]["name"], "report.tsv")
        self.assertEqual(downloaded.data[0]["data"][0]["asin"], "B0ZIP")


if __name__ == "__main__":
    unittest.main()
