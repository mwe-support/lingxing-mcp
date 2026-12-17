"""Refresh member store entitlements from Lingxing ERP's enterprise read APIs."""

from __future__ import annotations

import logging
import math
import os
import re
import threading
import time
from collections import defaultdict
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Callable

from .auth import AuthMatch
from .client import check_openapi_request_budget, openapi_request_budget
from .errors import LingxingClientError, LingxingConfigError
from .services import LingxingOpenAPIService

if TYPE_CHECKING:
    from .finance_settlement import FinanceSettlementScope

ACCOUNT_LIST = "/erp/sc/data/account/lists"
SELLER_LIST = "/erp/sc/data/seller/lists"
_LOG = logging.getLogger(__name__)
_STORE_SEPARATOR = re.compile(r"[,\uff0c;\uff1b\u3001\r\n]+")


def _rows(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise ValueError("Expected an array of objects")
    return value


def _catalog_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows = _rows(payload.get("data"))
    total = payload.get("total")
    if total not in (None, "", 0, "0") and int(total) != len(rows):
        raise ValueError("Incomplete ERP authorization catalog")
    return rows


def _id(value: Any) -> int:
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal() and int(value) > 0:
        return int(value)
    raise ValueError("Invalid ERP identifier")


def _name(value: str) -> str:
    return value.strip().casefold()


def _store_names(value: Any) -> set[str]:
    if isinstance(value, str):
        value = _STORE_SEPARATOR.split(value)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return set()
    return {_name(item) for item in value if item.strip()}


class ERPScopeRefresh:
    def __init__(
        self,
        service: LingxingOpenAPIService,
        uids: set[int],
        *,
        interval: float = 300,
        ads_interval: float = 600,
        max_age: float = 900,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not (math.isfinite(max_age) and 0 < interval < max_age and 0 < ads_interval < max_age):
            raise LingxingConfigError("ERP 权限刷新周期必须大于零且小于快照有效期")
        self._service = service
        self._uids = frozenset(uids)
        self._interval = interval
        self._ads_interval = ads_interval
        self._max_age = max_age
        self._clock = clock
        self._snapshot: tuple[float, dict[int, tuple[int, ...]]] | None = None
        self._seller_names: dict[int, str] = {}
        self._ad_snapshot: tuple[float, dict[int, set[int]]] | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._workers: tuple[threading.Thread, ...] = ()
        self.finance_settlement: FinanceSettlementScope | None = None

    @classmethod
    def from_env(cls, service: LingxingOpenAPIService, uids: set[int]) -> ERPScopeRefresh:
        try:
            interval = int(os.getenv("LINGXING_MCP_ERP_SCOPE_REFRESH_SECONDS", "300"))
            ads_interval = int(os.getenv("LINGXING_MCP_ERP_AD_ACCOUNTS_REFRESH_SECONDS", "600"))
            max_age = int(os.getenv("LINGXING_MCP_ERP_SCOPE_MAX_AGE_SECONDS", "900"))
        except ValueError as exc:
            raise LingxingConfigError("ERP 权限刷新周期与有效期必须为整数秒") from exc
        return cls(service, uids, interval=interval, ads_interval=ads_interval, max_age=max_age)

    def _profiles(self) -> dict[int, set[int]]:
        by_profile: dict[int, set[int]] = defaultdict(set)
        deleted = set()
        seen: set[tuple[int, int]] = set()
        rows = _rows(self._service.ad_accounts_for_scope())
        for row in rows:
            profile = _id(row.get("profile_id"))
            # A row without a resolvable SID cannot establish ownership.
            try:
                sid = _id(row.get("sid"))
            except ValueError:
                sid = 0
            identity = (sid, profile)
            if identity in seen:
                raise ValueError("Duplicate advertising account identity")
            seen.add(identity)
            status = row.get("status")
            if isinstance(status, bool) or status not in (0, 1, 2, "0", "1", "2"):
                deleted.add(profile)
                continue
            by_profile[profile].add(sid)
        by_store: dict[int, set[int]] = defaultdict(set)
        for profile, sids in by_profile.items():
            if profile not in deleted and len(sids) == 1 and 0 not in sids:
                by_store[next(iter(sids))].add(profile)
        return by_store

    def refresh_profiles(self, *, raise_on_failure: bool = False) -> bool:
        started = self._clock()
        try:
            with openapi_request_budget(60, cached_token_only=True):
                by_store = self._profiles()
                with self._lock:
                    check_openapi_request_budget("erp_scope_profiles")
                    self._ad_snapshot = (started, by_store)
        except Exception as exc:
            _LOG.warning("erp_scope_profiles_unavailable type=%s", type(exc).__name__)
            with self._lock:
                self._ad_snapshot = None
            if raise_on_failure:
                raise
            return False
        return True

    def refresh(self, *, raise_on_failure: bool = False) -> bool:
        if not self._uids:
            return False
        started = self._clock()
        try:
            try:
                payload = self._service.client.get_json(ACCOUNT_LIST)
                accounts = _catalog_rows(payload)
            except Exception:
                if self.finance_settlement is not None:
                    self.finance_settlement.invalidate_accounts()
                raise
            if self.finance_settlement is not None:
                self.finance_settlement.capture_accounts(payload, started)
            sellers = _catalog_rows(self._service.client.get_json(SELLER_LIST))
            by_name: dict[str, set[int]] = defaultdict(set)
            seen_sids = set()
            for row in sellers:
                sid = _id(row.get("sid"))
                name = row.get("name")
                if sid in seen_sids or not isinstance(name, str) or not name.strip():
                    raise ValueError("Invalid or duplicate seller record")
                seen_sids.add(sid)
                by_name[_name(name)].add(sid)
            by_uid: dict[int, list[dict[str, Any]]] = defaultdict(list)
            for row in accounts:
                uid = _id(row.get("uid"))
                if uid in self._uids:
                    by_uid[uid].append(row)
        except Exception as exc:
            _LOG.warning("erp_scope_refresh_failed type=%s", type(exc).__name__)
            if raise_on_failure:
                raise
            return False

        scopes: dict[int, tuple[int, ...]] = {}
        for uid, rows in by_uid.items():
            if len(rows) != 1 or str(rows[0].get("status")) != "1":
                continue
            stores = _store_names(rows[0].get("seller"))
            sids = {sid for name in stores if len(by_name.get(name, ())) == 1 for sid in by_name[name]}
            scopes[uid] = tuple(sorted(sids))

        with self._lock:
            previous = self._snapshot
            self._snapshot = (started, scopes)
            self._seller_names = {next(iter(sids)): name for name, sids in by_name.items() if len(sids) == 1}
        if previous is None or previous[1] != scopes:
            _LOG.info("erp_scope_refresh_updated active_uid_count=%d", len(scopes))
        return True

    def amazon_store_scope(self, match: AuthMatch) -> dict[int, str]:
        with self._lock:
            snapshot, names = self._snapshot, self._seller_names
        if snapshot is None or self._clock() - snapshot[0] >= self._max_age:
            raise LingxingConfigError("ERP 权限尚未刷新或已过期，暂不能访问", code="erp_scope_unavailable")
        sids = snapshot[1].get(match.lingxing_uid)
        if sids is None or any(sid not in names for sid in sids):
            raise LingxingConfigError("无法确认当前成员的亚马逊店铺权限", code="erp_scope_changed")
        return {sid: names[sid] for sid in sids}

    def resolve(self, match: AuthMatch) -> AuthMatch:
        if match.lingxing_uid is None:
            raise LingxingConfigError("当前账号未绑定领星 ERP UID", code="erp_uid_unbound")
        with self._lock:
            snapshot = self._snapshot
            ad_snapshot = self._ad_snapshot
        now = self._clock()
        if snapshot is None or now - snapshot[0] >= self._max_age:
            raise LingxingConfigError("ERP 权限尚未刷新或已过期，暂不能访问", code="erp_scope_unavailable")
        sids = snapshot[1].get(match.lingxing_uid)
        if sids is None:
            raise LingxingConfigError("ERP 账号已停用、缺失或无法唯一确认", code="erp_account_unavailable")
        by_store = ad_snapshot[1] if ad_snapshot is not None and now - ad_snapshot[0] < self._max_age else {}
        pairs = tuple((sid, profile) for sid in sids for profile in sorted(by_store.get(sid, ())))
        return replace(
            match,
            allowed_sids=sids,
            allowed_profile_ids=tuple(sorted(profile for _, profile in pairs)),
            profile_store_pairs=pairs,
        )

    def _run(self, refresh: Callable[..., bool], interval: float) -> None:
        delay = interval
        while not self._stop.is_set():
            started = self._clock()
            try:
                refresh(raise_on_failure=True)
            except Exception as exc:
                if isinstance(exc, LingxingClientError) and exc.code == "ad_scope_token_pending":
                    # This retry only checks the local cache; the store lane owns token acquisition.
                    next_poll = self._clock() + min(interval, 30)
                else:
                    delay = min(max(interval, self._max_age), delay * 2)
                    retry_after = exc.details.get("retry_after_seconds", 0) if isinstance(exc, LingxingClientError) else 0
                    next_poll = self._clock() + max(delay, retry_after)
            else:
                delay = interval
                next_poll = started + interval
            while not self._stop.is_set() and (remaining := next_poll - self._clock()) > 0:
                self._stop.wait(min(remaining, 3600))

    def start(self) -> None:
        if self._uids and not self._workers:
            self._workers = (
                threading.Thread(target=self._run, args=(self.refresh, self._interval),
                                 name="lingxing-erp-scope", daemon=True),
                threading.Thread(target=self._run, args=(self.refresh_profiles, self._ads_interval),
                                 name="lingxing-erp-profiles", daemon=True),
            )
            if self.finance_settlement is not None:
                from .finance_settlement import CATALOG_INTERVAL

                self._workers += (
                    threading.Thread(target=self._run, args=(self.finance_settlement.refresh_directory, CATALOG_INTERVAL),
                                     name="lingxing-finance-settlement-catalog", daemon=True),
                )
            for worker in self._workers:
                worker.start()

    def stop(self) -> None:
        self._stop.set()
