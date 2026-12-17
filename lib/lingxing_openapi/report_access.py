"""Bind report identifiers to the MCP member and authorized store that created them."""

from __future__ import annotations

import base64
import hmac
import json
import os
import secrets
from typing import Any

from .auth import AuthMatch
from .errors import LingxingConfigError

MAX_REFERENCE_LENGTH = 8192


class ReportAccess:
    def __init__(self) -> None:
        secret = os.getenv("LINGXING_APP_SECRET", "").strip()
        self.key = hmac.digest(secret.encode(), b"lingxing-mcp/scoped-reports/v1", "sha256") if secret else secrets.token_bytes(32)

    def _signature(self, payload: str) -> str:
        return hmac.digest(self.key, payload.encode("ascii"), "sha256").hex()

    def unwrap(self, handle: object, field: str, member: AuthMatch, sid: int) -> str:
        if not isinstance(handle, str) or len(handle) > MAX_REFERENCE_LENGTH or not handle.isascii():
            raise LingxingConfigError("无效的报告标识")
        prefix, _, rest = handle.partition(".")
        payload, _, signature = rest.partition(".")
        if prefix != "report1" or not hmac.compare_digest(self._signature(payload), signature):
            raise LingxingConfigError("请使用当前网关签发的报告标识")
        binding, upstream_id = json.loads(base64.urlsafe_b64decode(payload))
        if binding != [member.token_id, member.lingxing_uid, sid, field]:
            raise LingxingConfigError("报告不属于当前成员、店铺或标识类型")
        return upstream_id

    def wrap_result(self, result: dict[str, Any], member: AuthMatch, sid: int) -> dict[str, Any]:
        data = result.get("data")
        if not isinstance(data, dict):
            raise LingxingConfigError("领星未返回可验证的报告结果")
        scoped = dict(data)
        for field in ("task_id", "report_document_id"):
            upstream_id = data.get(field)
            if upstream_id in (None, ""):
                continue
            if type(upstream_id) not in (str, int) or not str(upstream_id).strip():
                raise LingxingConfigError("领星返回了无效的报告标识")
            scoped[field] = self.wrap_value(str(upstream_id), field, member, sid)
        return {**result, "data": scoped}

    def wrap_value(self, value: str, field: str, member: AuthMatch, sid: int) -> str:
        body = [[member.token_id, member.lingxing_uid, sid, field], value]
        payload = base64.urlsafe_b64encode(json.dumps(body, separators=(",", ":")).encode()).decode("ascii")
        return f"report1.{payload}.{self._signature(payload)}"
