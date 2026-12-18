# Lingxing MCP Update Log

This log records MCP tool-surface changes. Each entry must list added tools, removed tools, built-in role allowlist changes, production `LINGXING_MCP_ROLE_TOOLS` changes when touched, and validation results.

## 2026-12-18: Amazon FBM delivery-time filtering

- Pagination follow-up: an HTTP check detected shuffled ERP index rows. Read aligned 100-row batches, sort within each batch, and bind a digest for partial-batch continuation. Changing membership still fails closed. No tools, role grants or production role overrides changed. Validation: 198 offline tests passed; isolated live runs at page lengths 2, 1, 3 and 2 yielded the same four orders in the same order.

- Added tools: none. Removed tools: none. Built-in role allowlists and production `LINGXING_MCP_ROLE_TOOLS`: unchanged. The existing `lingxing_amazon_fbm_orders` remains restricted to scoped HTTP operations members.
- List accepts `time_type`: default `purchase_time` or ERP `delivery_time` for shipped orders only. Reconcile Amazon-only ERP shipment candidates against the native FBM list before issuing detail references. See [filters and limits](amazon-fbm-orders.md).
- Review fixes: verify every returned shipment candidate before exposing counts, pin the complete authorized shop mapping across pages, and reconcile exact purchase seconds with bounded splitting for busy periods.
- Pre-release validation: compile checks, role policy and 197 offline tests passed. In an isolated MCP process with live read-only data, both seven-day filters matched the same four orders; all details showed shipped and all four ERP timestamps matched sales outbound times. A single-day control returned zero by purchase and three by delivery.

## 2026-12-17: Amazon FBM Order Management for Operations

- Added `lingxing_amazon_fbm_orders`, an Amazon-only read tool for the ERP order-management list and detail. Removed no tools.
- Built-in role eligibility: ERP-scoped HTTP `operations` +1. Deployment updates only `LINGXING_MCP_ROLE_TOOLS.operations` (+1); finance, minimal, custom roles, member tokens and ERP UID bindings are unchanged.
- List by one SID or traverse current ERP-authorized Amazon shops with a signed cursor. If both dates are omitted, use the Beijing calendar day; if supplied, both are required. Bounded single-shop upstream pages return row SIDs; totals are final only when the complete scope is scanned.
- Detail requires the signed member/UID/store/time-bound reference and matching SID. Cross-store, cross-member, expired or unverifiable results are refused. No writes, multiplatform data, buyer messages, comments, profit fields or attachments are exposed.
- Validation: 184 offline tests and role-policy verification passed. Release review follow-ups cover nonadjacent page repeats, explicit pagination bounds, no-store denial, in-flight reference expiry, string identifiers and oversized audit redaction. Isolated HTTP tests confirmed real list-to-detail calls and negative permissions, and a single logical default query completed a 149-shop authorized scope. See the [API and deployment contract](amazon-fbm-orders.md).

## 2026-12-16: eBay and AliExpress Order Settlement Support

- Added and removed tools: none. Expanded `lingxing_multiplatform_settlement_profit_order_details` query and Excel export with eBay (`10003`) and AliExpress (`10005`) via the same v2 settlement endpoint.
- Built-in roles and production `LINGXING_MCP_ROLE_TOOLS` unchanged. The order tool remains finance-only; selected platform activation and per-member ERP shop constraints still apply. The separate settlement summary retains its original three-platform scope.
- Read-only v2 order reconciliation matched ERP exports for eBay (88 rows) and AliExpress (40 rows) at workbook display precision. Identity catalog extension preserves previously pinned identities, rejects conflicting names, and is part of staged validation.
- Validation: 159 offline tests and default role-policy checks passed. Existing summary scope, supported role counts and cross-member export download protection remain covered.

## 2026-12-16: Multiplatform Settlement Order Details and Excel

- Added `lingxing_multiplatform_settlement_profit_order_details` for a bounded order-detail read or a complete background Excel export. Removed no tools.
- Built-in role eligibility: finance +1, only when enabled with verified ERP shop scope; operations, minimal and other roles unchanged. The existing summary and production role overrides are unchanged; the order tool has its own systemd drop-in and platform list.
- See the [request, artifact and release contract](finance-settlement-order-details.md). The ERP order workbook defines 51 columns and two header rows. Order API reconciliation matched 729 rows over 15 TikTok, Shopify and Walmart shops at workbook display precision; AliExpress and eBay are outside this release.
- Validation: 156 offline tests plus default role-policy checks passed. Deployment acceptance additionally checks authenticated workbook download on the existing public `/mcp` route.

## 2026-12-16: Finance Multiplatform Settlement Profit

- Added: `lingxing_multiplatform_settlement_profit` (read-only store summary). Removed: none.
- Built-in role eligibility: `finance +1`, visible only to active HTTP finance members with verified ERP store grants and when explicitly enabled. `operations`, `minimal`, other roles, and default visible tool counts are unchanged. No change to the production `LINGXING_MCP_ROLE_TOOLS` override is needed.
- MCP finance grants tool access. The actual store scope combines live ERP account grants and a complete multiplatform shop directory with tenant-specific identity pins. No separate member grant file is needed. Returns only verified single-store metrics in the original currency; no order detail, shared totals, partial replies, or exports.
- See the [tool contract and release gates](finance-settlement-pilot.md). Read-only OpenAPI probes confirmed single-store response fields and two-store filtering in samples from TikTok, Shopify and Walmart. No ERP web export reconciliation was performed.
- Validation: 145 offline tests and the default role-policy check passed. Local HTTP tool listings remained at finance 22 / operations 77 with the flag off; an eligible finance member received 23 tools with the flag on, while operations stayed at 77. The snapshot records 115 registered tools.

## 2026-12-09: Use Safe Error Codes in FBA Shipment Warnings

- Added/removed tools and role allowlist changes: none. FBA detail warnings reuse the public ERP error code policy: bounded numeric codes and allowlisted local symbolic codes only. Unrecognized codes are omitted without changing the warning status, shipment summary or verified details.
- Validation: 132 local tests and role-policy checks passed. Sanitized scoped HTTP regression covers supported and unsupported error codes in partially successful shipment results. No production settings or deployment changed.

## 2026-12-09: Restrict Errors From Shared ERP Catalogs

- Added/removed tools and role allowlist changes: none. Scoped members no longer receive unvalidated upstream error bodies, messages or endpoint URLs, even when authorization is unchanged. Safe codes and numeric retry delays remain available, without changing internal retry handling or the audit ID.
- Reproject the smoke account count against the final scope snapshot. Revoking an unselected Profile removes its contribution without rejecting the selected Profile's diagnostics.
- Validation: 131 local tests and role-policy checks passed. Sanitized fixtures exercise real product, seller and ad catalog handlers for structured and HTTP errors, and a same-store count update between service return and gateway response. No production settings or deployment were changed.

## 2026-12-09: Verify Scoped Ads, Cached Products, and Derived Orders

- Added/removed tools and role allowlist changes: none. Added optional `profile_id` to the existing ASIN daily advertising rollup and refreshed the tool snapshots. No production configuration or deployment changes.
- Scoped smoke checks bind the Profile actually used to the final gateway authorization check, withholding results or errors when it is revoked or expires. The shared product catalog is projected by verified parent, ASIN, price and parent-ASIN SIDs on every call without exposing enterprise counts.
- Multi-channel orders validate the list scope before requesting detail and validate returned detail identity, including nested return order IDs and transaction row SIDs. Incomplete ownership evidence withholds the relevant detail and any unverified transaction aggregate.
- Validation: 130 offline tests and role-policy checks passed. Sanitized fixtures cover ad errors and final response authorization, cold/warm cache and alternating members, multi-channel detail and revocation, and explicit or expired Profile selection.

## 2026-12-09: Recheck ERP Scope on Upstream Errors

- Added/removed tools and role allowlist changes: none. The gateway rechecks ERP scope on both successful and failed scoped calls. A revoked or expired scope replaces the original upstream error with the authorization error before serialization. An unchanged scope preserves the original error behavior.
- Validation: 124 offline tests and role-policy checks passed. Fake HTTP regression cases cover store revocation, Profile-only revocation, expiration, and a download error after revocation. They check the entire MCP response for sensitive fixture details. No production configuration or deployment was changed.

## 2026-12-09: ERP Scope Review Follow-up

- Added/removed tools: none. Role allowlists remain operations 77, finance 22, and minimal 14. Optional `profile_id` was added to the existing ASIN weekly rollup, and scoped calls use only the verified Profile. Refreshed the tool snapshots. No production environment, token, or service changes.
- Scoped requests recheck their actual SIDs and Profiles after waiting for the shared limiter, before an outbound request and again before returning data. Finance FBA inventory rejects an entire returned row if the row or any child does not have the requested SID.
- Account/store polls do not wait for ad pagination or for the ad task to refresh a token. The authorization-only ad catalog uses a valid cached token, validates complete unique identities and has a 20-page cap and a 60-second request budget checked at publication. Deleted or unknown Profile states grant no access. Failed polls back off from completion; an HTTP 429 `Retry-After` cools the affected endpoint at entry and before send. Snapshot expiration is independent and is not extended by failure.
- Validation: 122 offline tests and role-policy validation, including no transport invocation for scope revoked or expired during the limiter wait, store revocation during a blocked ad lookup, catalog completeness and bounds, deleted Profiles, nested FBA stock SID attribution, and 429 cooldown/backoff.

## 2026-12-09: ERP-Scoped Operations and Finance

- Added or removed globally registered tools: none (114 registered). Tool membership stays at operations 77, finance 22, and minimal 14. There is no separate `restricted_operations` allowlist; legacy token role names resolve to `operations`, and legacy override keys are ignored.
- FBA shipments stay in operations, and report-task creation, query, download, and URL refresh stay in both operations and finance. FBA requests are checked against the member's SID scope and verify shipment ownership before detail calls. Report follow-ups require gateway-signed member/store-bound identifiers; direct URLs and caller-supplied seller, region, or marketplace overrides are rejected.
- Both roles deny tool calls without an ERP UID or nonempty SID scope. Implicit advertising Profiles must be authorized, and smoke checks do not silently switch stores. Order detail and local product cost retain their shared behavior after member checks.
- One HTTP gateway worker refreshes account/store scope every five minutes and the seller advertising catalog every ten minutes. Requests intersect cached SID/Profile pairs with current store grants and resolve implicit Profiles without a catalog lookup. Store revocation also revokes its Profiles on the same store poll. Each snapshot expires independently after 15 minutes; neither falls back to token-file scopes. Refresh calls share the existing one-request-per-second endpoint queues by default.
- Rollout prerequisite: verify and provision the ERP UID binding for every active operations and finance member, preserving disabled members. Production `LINGXING_MCP_ROLE_TOOLS`, token records and service were not changed.
- Validation: 111 local regression tests and role-policy checks. The earlier 3,129 SID replay validated store checks. A one-hour A/B replay ran the previous and optimized code against the same ERP snapshot and workload (four operations and three finance members). At the first store poll all seven lost the selected SID and related Profile without needing the next ad poll; retained scopes still worked. Background metadata reads fell from 36 to 30, and 48 ad reads with an implicit Profile went from 48 extra directory lookups to zero. No upstream calls, ERP writes, production changes, or tool-list changes were made in the optimized replay.

## FBA Shipment Detail Enrichment

- Expanded the existing `lingxing_fba_shipments` tool with shipment reference, carrier method, address summaries, transport-specific tracking documents, and item-level declared-minus-received quantities.
- No tools added or removed; built-in roles, production role configuration, default response, and default upstream call count are unchanged. Optional `logistics` uses the existing list response; `sta_detail` reuses its existing request for optional reference and pickup fields.
- See the [FBA shipment guide](FBA/fba-shipments.md) for tracking status and address filtering rules.
- An isolated six-shipment read-only check verified reference IDs, carrier method names, filtered addresses, per-item differences, and empty freight documents. Summary and list-only enrichment each issued one upstream POST; the existing full-detail request used the same endpoint sequence as before.
- Review follow-up: merge already-fetched SPD tracking sources; distinguish missing, empty, incomplete and conflicting data. Clarify that quantity differences are per upstream item row and do not aggregate matching SKUs.
- Validation: 99 regression tests, role-policy checks, and tool snapshot verification passed.

## 2026-11-29: FBA Shipment Query

- Added `lingxing_fba_shipments`: read-only shipment list with optional item, STA detail, box, and receipt views. See [FBA shipment query](FBA/fba-shipments.md) for the API mapping and scope checks.
- Removed tools: none. Built-in `operations` gains one tool (76 to 77); `minimal`, `finance`, and `restricted_operations` are unchanged. For the production role override, append only `lingxing_fba_shipments` to `operations`; do not change member tokens or other roles.
- Isolated MCP calls verified two-page listing without duplicates across two authorized US storefronts. Both returned STA details, STA boxes, and historical receipt records. The sampled non-STA shipment returned an empty box list through the non-STA endpoint.
- The official list returned a shipment for the wrong SID when queried by exact number; the MCP rejected the result without returning records or requesting details. A fixture also checks that receipt rows from other shipments are discarded even when the upstream SID echoes the authorized store.
- Review follow-up: reject ambiguous non-STA boxes before sending the detail request; keep summary data on malformed receipt pagination; distinguish missing product data from empty arrays; project scalar fields only and preserve the separate STA local box ID.
- Follow-up validation covers malformed box items and pallet lists, strict receipt pagination data, and read timeouts that leave the shipment summary intact.
- Python compilation, 94 MCP and OpenAPI regression tests, role-policy checks, and the isolated two-store smoke test passed on the revised candidate. Tool snapshots contain 114 registered tools. The repository's separate release-audit script was unavailable.

## 2026-11-16

### Official API Contract Reconciliation
- Audited all 109 distinct upstream API paths used by the 113 registered tools against the current official documentation, including aggregate dependencies and gated advertising writes. Sources, retrieval timestamps, hashes, and request fields are recorded in `official-api-contracts-2026-11-16.json`; conclusions are in `official-api-audit-2026-11-16.md`.
- Moved 21 advertising daily reports to V2 cursor pagination, fixed mutually exclusive offset/cursor handling, and made missing-total pagination continue instead of silently stopping after one page. Repeated or prematurely terminated cursors fail explicitly.
- Corrected required SP/SB selectors, campaign/aggregation inputs for 13 hourly tools, Listing/product-performance outbound SID types, return-analysis sort casing, source-order smoke dates, and documented date/search limits. Statistics no longer advertise the undocumented monthly flag; monthly finance reports require the same YYYY-MM month.
- Added exact advertising item schemas, official Profile key spellings, known batch limits, strict boolean write controls, and conditional state/bid/base-value checks. No real business write was used for validation. Conflicting negative-ASIN activity-level prose versus required adGroupId is recorded explicitly.
- Added/removed tools: none. Tool inputs and descriptions changed; built-in role allowlists and production `LINGXING_MCP_ROLE_TOOLS` are unchanged. Role counts remain minimal 14, operations 76, restricted_operations 73, finance 22; the production custom codex_ads_test role has 31 tools. Refreshed both tool snapshots and included the restricted role in the snapshot generator.
- Preserved existing conservative queues rather than increasing production traffic. Corrected four conservative-source labels and routed token acquisition/refresh through the same queue advertised by rate-limit policy.
- Production source backup: `/public/lingxing-mcp-backups/api-contract-sync-20261116-122511`. Final candidate and production validation results are recorded in the audit report. The repository release-audit script remains unavailable.
- Final validation: 83 tests, production compile, role checks, 20 live read-only service scenarios (including all 13 hourly tools), bounded cursor/parameter probes, and public MCP smoke checks passed. The smoke test reported 11 successful business flags and no warnings.
- Current documentation says uppercase return-analysis sortType, but live uppercase requests fail with `sortType只能是asc或desc`; lowercase succeeds. The service accepts either input case and sends lowercase, records the discrepancy, and preserves the verified offset displacement semantics and length=200.
- Annotated source marker: `lingxing-official-api-contract-sync-2026-11-16`; the earlier Bearer-migration tag remains unchanged and is an ancestor of this update.

### IMPORTANT: Lingxing Official API Bearer Authentication Migration
- Annotated Git tag: `lingxing-official-auth-bearer-migration-2026-11-16`. This marks the upstream authentication change required before Lingxing retires Query token support on 2027-01-01. Future releases must include this commit. Official source: https://apidoc.lingxing.com/new/guides/new-instructions/
- Business API GET and POST requests now send the Lingxing token only through `Authorization: Bearer`; `app_key`, `timestamp`, and `sign` remain in the URL Query.
- Signing is unchanged: the original token participates once under `access_token`; the Authorization field name and Bearer prefix are not signed. Token acquisition/refresh keep their multipart requests.
- Extra advertising/version headers are preserved; caller-supplied Authorization headers cannot override the token used for signing. Legacy GET `access_token` query input is ignored without mutating the caller's dictionary.
- Added/removed tools: none. Tool schemas, built-in role allowlists, production `LINGXING_MCP_ROLE_TOOLS`, and MCP gateway authentication are unchanged; tool snapshots do not require regeneration.
- Validation: 63 focused client/service/MCP/token-auth/audit/header tests and production Python compilation passed. Real read-only GET seller-list and POST advertising-account requests both returned code 0; transport assertions confirmed one Bearer header and no Query token.
- Production restarted successfully and health checks passed. All 14 bootstrap-token tool definitions remained identical. Public MCP health/authentication passed; seller-list GET returned 148 rows and advertising-account POST returned 146 rows. No advertising write API was executed.
- Source/test/documentation backup: `/public/lingxing-mcp-backups/bearer-token-20261116-111346`; original file hashes and the pre-change Git archive are preserved.
- The repository release-audit script is unavailable; the focused tests, production checks, and scoped diff inspection above provide the available validation.

### Added Tools
- None.

### Removed Tools
- None globally.

### Built-In Role Allowlist Changes
- Restored `lingxing_return_analysis` to `restricted_operations`, increasing the role from 72 to 73 visible tools.
- The remaining restricted-role exclusions are `lingxing_report_export_query`, `lingxing_report_export_download`, and `lingxing_report_export_refresh_url`.

### Permission Enforcement
- Restricted callers now treat return-analysis `storeId` as a SID array. Omitted values are replaced with all authorized SIDs; explicit values must be a subset.
- Return-analysis nested `sid` values are checked before MCP output is returned, and any unauthorized or malformed SID fails closed.
- Changed the endpoint page size from 1000 to 200. Live research confirmed `length=1000` returns `code=400`, while 200 succeeds.

### Production Role Override
- No `LINGXING_MCP_ROLE_TOOLS` override change is required; `restricted_operations` uses its built-in allowlist.

### Validation
- Python compile and 60 focused tests passed; role-policy validation passed with `restricted_operations=73`.
- Production deployed from merged PR #12 at commit `898f371`.
- A temporary restricted token with only SID 7787 returned 73 tools. A return-analysis call without `storeId` returned 25 records whose nested SID values were exclusively 7787; an explicit request for SID 7789 was rejected before the business handler ran.
- The temporary token was removed after verification. Its old value, Jennifer, and Sienna returned HTTP 401; the admin token returned HTTP 200 and the service remained active.
- Production backup: `/root/lingxing-mcp-backups/20261116100743-pre-restricted-return-analysis`.
- Release audit was unavailable because the repository and adjacent template directory do not contain `release_audit.py`.

## 2026-11-15

### Restricted Role Follow-Up
- Restored `lingxing_order_details` and `lingxing_local_product_costs` to `restricted_operations` as shared enterprise information, increasing the role from 70 to 72 visible tools.
- The remaining restricted-role exclusions are `lingxing_return_analysis`, `lingxing_report_export_query`, `lingxing_report_export_download`, and `lingxing_report_export_refresh_url`.
- Confirmed from current MCP schemas and Lingxing documentation that report task query and URL refresh accept store context through `sid` locally, which resolves to the upstream-required `seller_id` and `region`. Report download also accepts `sid`, but its direct `url` mode has no store binding; the report tools remain excluded until restricted callers are required to use an authorized SID and direct URL mode is blocked.
- Compile and 59 focused tests passed; role validation passed with `restricted_operations=72`.
- Production deployed from merged PR #10 at commit `c560c05`. A temporary restricted token returned 72 tools, included both restored tools, excluded all four remaining restricted tools, and successfully called `lingxing_local_product_costs` with a non-existent test SKU.
- The temporary token was removed after verification. Its old value, Jennifer, and Sienna returned HTTP 401; the admin token returned HTTP 200 and the service remained active.
- Production backup: `/root/lingxing-mcp-backups/20261115171412-pre-restricted-common-tools`.

### Added Tools
- None.

### Removed Tools
- None globally.

### Built-In Role Allowlist Changes
- Added `restricted_operations`; after the follow-up above, it has 72 visible tools and excludes `lingxing_return_analysis`, `lingxing_report_export_query`, `lingxing_report_export_download`, and `lingxing_report_export_refresh_url`.
- The four excluded tools do not yet enforce their available store fields for restricted callers or safely constrain direct report URLs.
- Existing `minimal`, `operations`, and `finance` allowlists are unchanged.

### Permission Enforcement
- Member token records can bind `lingxing_uid`, `allowed_sids`, and `allowed_profile_ids`; token rotation, revocation, and role changes preserve this scope.
- Restricted calls reject out-of-scope SID and advertising Profile IDs before invoking business handlers.
- Omitted plural `sids` filters are replaced with the authorized SID list; seller and advertising account results are filtered before return.
- Seller-ID-only filters are rejected for restricted users until they have an explicit SID ownership mapping.
- Missing or empty restricted scope fails closed.

### Production Role Override
- No `LINGXING_MCP_ROLE_TOOLS` override change is required; the new built-in role is used directly.
- Existing production overrides remain `operations=76` and `codex_ads_test=28`.

### Validation
- Python compile passed for `lib` and `mcp-servers`.
- The focused OpenAPI, service, MCP, token-auth, audit, and HTTP-header suites passed: 59 tests.
- Role validation passed with `minimal=14`, `operations=76`, `restricted_operations=70`, and `finance=22`.
- The registered tool surface remains 113; no tool snapshot regeneration was needed because no tool definition or schema changed.
- Production deployed from merged PR #8 at commit `382d689`.
- Jennifer is bound to Lingxing UID `10544743` with 145 exact Amazon SIDs and 140 advertising Profile IDs; 15 unmatched permission names remain denied. Sienna is bound to UID `11575880` with 148 exact Amazon SIDs and 143 advertising Profile IDs, with no unmatched names. Both member tokens remain disabled.
- A temporary restricted production token returned 70 tools, excluded all six unsafe tools, returned only its one authorized seller row, and rejected an out-of-scope product-search SID before the business handler ran.
- The temporary token was removed after verification. Its old value, Jennifer, and Sienna all returned HTTP 401; the admin token returned HTTP 200 and the service remained active.
- Production backup: `/root/lingxing-mcp-backups/20261115162949-pre-restricted-operations`.
- Release audit was unavailable because the repository and adjacent template directory do not contain `release_audit.py`.

## 2026-10-20

### Added Tools
- `lingxing_product_search`
  - Searches partial product-name terms against `local_name` and `item_name`, normalizes case and spacing, tolerates short inserted modifiers, ranks all-term matches first, and returns compact ASIN candidates without exposing the full catalog.
  - Supports intersecting filters for `country_codes`, `sids`, and partial `store_names`; searches all active stores when no store filter is supplied.
  - Uses one batched, paginated `/bd/productPerformance/openApi/asinList` query for up to 200 active stores with `summary_field=sku` and `is_recently_enum=false`.
  - Defaults to 20 results and caps output at 50.
  - Returns only `local_name`, `asins`, `store_count`, up to 10 `stores_preview` entries, and an explicit `stores_truncated` flag; ranking diagnostics remain internal.
  - Caches the all-active-store catalog for 60 seconds so consecutive search/filter changes do not repeatedly hit the capacity-1 product-performance endpoint.

### Removed Tools
- None.

### Built-In Role Allowlist Changes
- `minimal`: 13 -> 14; added `lingxing_product_search`.
- `operations`: 75 -> 76; added `lingxing_product_search`.
- `finance`: no change.

### Production Role Override
- Added `lingxing_product_search` to the active `operations` allowlist, increasing its visible tool count from 75 to 76.
- Left the existing `codex_ads_test` override unchanged.

### Validation
- Local compile passed.
- OpenAPI/service tests passed: 43 tests.
- MCP/auth/audit tests passed: 21 tests.
- Role validation passed with `minimal=14`, `operations=76`, and `finance=22`.
- Tool snapshot regenerated with 113 registered tools.
- Live API research confirmed SKU-dimension product results include Chinese `local_name` and ASIN mappings; SID 7787 returned 80 catalog rows in one page.
- Live API research confirmed one product-performance request can batch stores across marketplaces; an AU + US sample returned rows for both SIDs.
- Isolated branch smoke test for `query=广告机/LED` + `sids=[7787]` matched 22 products and returned ranked ASIN candidates from both `local_name` and `item_name`.
- Isolated branch smoke test for `query=广告机` + `country_codes=[DE]` + `store_names=[MWE]` selected only MWE-DE and matched 16 products.
- Case and spacing tests cover `360 photo booth`, `360 Photo Booth`, `iPad Photo Booth`, `3D扫描`, and `3D 扫描 Photo Booth`; the expected product ranks first in every case.
- All-store research covered 146 active stores and 313 catalog rows in one page; `桌面广告机` matched 2 products and `触摸壁挂` matched 5 products despite inserted modifiers such as `款`, `式`, and `可`.
- Production deployed through product-search PRs #2, #3, #4, and #6.
- Production `tools/list` returned 76 operations tools and included `lingxing_product_search` with visible rate-limit guidance.
- Seven consecutive production MCP calls covered `360 photo booth`, `360 Photo Booth`, `iPad Photo Booth`, `桌面广告机`, `触摸壁挂`, `3D扫描`, and `3D 扫描 Photo Booth`. Every call returned the expected first candidate.
- The first production call populated the catalog cache; the following six calls reported `catalog_cache_hit=true` and did not trigger upstream code 103.
- Cloudflare public MCP verified the final candidate contract. A product linked to 46 stores returned 10 `stores_preview` entries, `stores_truncated=true`, and no ambiguous legacy `stores` field.
- Service and audit journal are active with zero service restarts and zero new tracebacks, disconnect errors, or audit write failures.
- Production backup: `/root/lingxing-mcp-backups/20261020184559-pre-product-search`.
- Release audit was not run because neither repository nor template `release_audit.py` exists.

## 2026-08-13

### Runtime And Audit Logging
- Added one-line JSON audit events for HTTP MCP POST requests, including audit ID, member token ID, role, MCP method, tool name, bounded argument metadata, outcome, duration, byte counts, record counts, and error code.
- Audit events exclude credentials, Authorization headers, argument values, response bodies, business records, and full error messages.
- Added `X-Mcp-Audit-Id` to HTTP responses for client/server correlation.
- `BrokenPipeError` and `ConnectionResetError` during response delivery are now recorded as `client_disconnected` without Python traceback noise.
- Malformed JSON, invalid content lengths, serialization failures, and unexpected dispatcher failures receive an audit ID and bounded error event instead of bypassing audit logging.
- Audit writes are serialized across HTTP worker threads; log write failures do not crash request handlers.
- Successful `ping` and `notifications/initialized` events are suppressed to prevent routine keepalives from consuming the 30-day audit budget; failures for those methods remain auditable.
- Added a dedicated systemd journal namespace with a maximum 30-day retention, an approximately 256MB target cap, 32MB file cap, daily rotation, compression, and 1GB filesystem free-space reserve. Namespace rate dropping is disabled so authorized request bursts remain auditable.
- Added `docs/mcp-audit-logging.md` and synchronized deployment/admin instructions.
- Added `scripts/verify_mcp_audit.py` for credential-safe live verification of audit headers and journal events.
- Existing one-call XLSX export orchestration now returns `mcp_audit_id` in its compact terminal summary, linking large exports to server audit metadata without printing records.

### Cloudflare Tunnel
- Added a hardened Compose baseline pinned to cloudflared `2026.7.3`.
- Changed the deployment contract from command-line/environment token exposure to a root-owned read-only token file.
- Fixed Tunnel transport to HTTP/2 after repeated QUIC idle-timeout and reconnect errors in production logs.
- Limited Tunnel JSON logs to 10MB x 3 and added memory/PID limits.
- Removed the MCP bootstrap Bearer from systemd `ExecStart` arguments; the server now reads it only from the root-owned EnvironmentFile.

### Tool Surface And Roles
- Added tools: None.
- Removed tools: None.
- Built-in role allowlists: No change.
- Production `LINGXING_MCP_ROLE_TOOLS`: No change.

### Validation
- Local Python compile passed.
- OpenAPI/service/export tests passed: 42 tests.
- MCP/auth/audit tests passed: 15 tests.
- Remote Python compile passed.
- Remote OpenAPI/service/export tests passed: 42 tests.
- Remote MCP/auth/audit tests passed: 15 tests.
- Production `lingxing-mcp.service` and `systemd-journald@lingxing-mcp.service` are active. The service uses `LogNamespace=lingxing-mcp` with the documented retention settings loaded.
- Live `tools/list` returned 75 operations tools and a matching audit event. A local `lingxing_rate_limit_policy` call returned successfully with token ID, role, tool name, bounded argument names, duration, and byte counts in one JSON line.
- Live successful `ping` suppression verified; errors and disconnects remain logged by policy and tests.
- Audit reliability follow-up: unauthenticated bodies no longer supply method/tool/key metadata; failed primary audit writes emit a metadata-only health event; deployment now fails if the journal namespace cannot start; live verification polls for journal events instead of relying on one fixed delay.
- cloudflared `2026.7.3` registered four HTTP/2 connections with zero restarts. The running command uses `--token-file`, the old `.env` is empty, and the token file is root-owned mode `0600`.
- Tunnel Docker logs are limited to 10MB x 3; no Tunnel request or transport errors appeared after cutover.
- Backup created at `/root/lingxing-mcp-backups/20260813155225` before production files were changed.

## 2026-07-13

### Added Tools
- `lingxing_shipment_settlement_report`
  - Official API: `POST /cost/center/api/settlement/report`
  - Supports targeted queries by `sids` or `amazon_seller_ids`; if neither is provided, the service resolves all Amazon stores and submits the complete SID/seller ID arrays in one MCP call.
  - Automatically merges all pages with the official `offset/length` page size limit of 1000.
  - Defaults to `response_mode=summary`; `response_mode=full` is reserved for the local Excel exporter.
- `lingxing_sales_outbound_orders`
  - Official API: `POST /erp/sc/routing/wms/order/wmsOrderList`
  - Supports targeted queries by `sids` or `amazon_seller_ids`; if neither is provided, the service omits optional `sid_arr` for an all-store query in one MCP call.
  - Automatically merges all pages with the official `page/page_size` page size limit of 200.
  - Defaults to `response_mode=summary`; `response_mode=full` is reserved for the local Excel exporter.

### Export Orchestration
- Added `scripts/export_mcp_xlsx.py` and the dependency-free `lib/lingxing_openapi/xlsx_export.py` writer.
- Added `lib/lingxing_openapi/xlsx_profiles.py` with fixed ERP web-export layouts for the 52-column shipment settlement report, 56-column Transaction report, and 68-column sales outbound report.
- Extended the exporter to support the existing `lingxing_profit_report_order_list` tool. All three large-report tools now default to summary mode and reserve `response_mode=full` for the local exporter.
- One exporter run makes one MCP `tools/call`; all official pagination remains inside the MCP service, and the client does not loop over SID or seller ID.
- Full records stay inside the exporter process. Terminal and MCP text content contain compact metadata only, while the generated `.xlsx` includes all verified rows.
- The exporter uses an explicit non-secret User-Agent so Cloudflare does not reject Python's default `urllib` signature with error 1010.
- Added `docs/mcp-excel-export.md` with MCP-only Codex prompting, authentication sources, targeted/full-store examples, pagination guarantees, and truncation checks.
- Long identifiers are written as text; empty reports retain fixed headers; outbound `product_info` is expanded to product rows with order-level vertical merges.
- Columns shown by ERP but absent from the corresponding OpenAPI response remain blank and are reported in `unavailable_columns`; the exporter does not guess finance values by joining unrelated reports.
- Real-export reconciliation confirmed that the outbound OpenAPI omits the ERP `库位` column; it is retained as a blank, explicitly unavailable field.
- Corrected outbound ERP field semantics for order type codes 2/3, full consignee address, product-level declaration currency, and declaration weight with the web-export `g` suffix.

### Existing Tool Changes
- `lingxing_profit_report_order_list`: added compact `response_mode` and `preview_limit` behavior for safe large-result handling; no endpoint change.
- `lingxing_shipment_settlement_report`: all-store selection now sends only active (`status=1`) Amazon stores. Explicit SID or seller-ID filters can still target inactive stores. Selected stores are grouped by `marketplace_code` inside the service before pagination because a mixed-marketplace request can return an empty result; clients still make one MCP call.
- `lingxing_sales_outbound_orders`: no MCP schema change; Excel output now follows the ERP web export and expands product details.

### Removed Tools
- None

### Built-In Role Allowlist Changes
- `operations`: 73 -> 75
  - Added: `lingxing_shipment_settlement_report`, `lingxing_sales_outbound_orders`
  - Removed: None
- `finance`: 19 -> 22
  - Added: `lingxing_shipment_settlement_report`, `lingxing_sales_outbound_orders`, existing tool `lingxing_profit_report_order_list`
  - Removed: None
- `minimal`: no change

### Active Production Role Snapshot
- `operations`: production override updated to include both new tools.
- `finance`: both new tools and the existing Transaction tool are available through built-in role defaults.
- Tool descriptions use MCP invocation language and do not instruct agents to operate the Lingxing browser UI.

### Validation
- `python -m compileall -q lib mcp-servers scripts skills` passed locally and remotely.
- OpenAPI/client/service tests passed locally and remotely: 41 tests.
- MCP/auth/server tests passed locally and remotely: 8 tests.
- `validate_role_permissions.py` passed with `minimal_count=13`, `operations_count=75`, and `finance_count=22`.
- Production `LINGXING_MCP_ROLE_TOOLS` was backed up at `/etc/lingxing-mcp/lingxing-mcp.env.backup-20260713223531`; `operations` was updated from 73 to 75 tools, while `codex_ads_test` remained at 28.
- `lingxing-mcp.service` restarted successfully and remained `active`; `/healthz` reported 15 active member tokens.
- Live HTTP MCP `tools/list` returned 75 tools for `operations` and 22 for `finance`. Both roles included all three exportable report tools, `response_mode`, and visible `限流：` guidance.
- The first all-store shipment settlement smoke test returned zero rows. Further live diagnosis showed the decisive upstream behavior: 20 active US stores returned 6314 rows, while a mixed-marketplace array returned zero. The service now groups by marketplace internally; active-store filtering remains in place to keep the default scope operationally correct.
- Final all-store shipment settlement export returned 7006 data rows across 23 upstream pages. Its 52-column header exactly matched the ERP workbook, and all 6290 ERP sample keys `(订单号, 配送编号, MSKU)` were present in the MCP export.
- Final Transaction export returned 8958 rows across 9 upstream pages. Its 56-column/two-row header and complete row multiset exactly matched the ERP workbook after applying the ERP percentage display format.
- Final sales outbound export returned 729 orders across 4 upstream pages and expanded them to 786 product rows. The overlapping ERP sample order matched all 68 columns except `库位`, which the OpenAPI does not return and the exporter now reports as unavailable.
- MCP-only Excel comparison for sales outbound orders used the same date range: all stores returned 729 rows across 4 pages, while SID 7806 returned 79 rows across 1 page. All 79 filtered `wo_number` values were present in the all-store workbook, and every filtered row had SID 7806.
- The two comparison workbooks were generated without printing record JSON: `lingxing-sales-outbound-all-2026-06.xlsx` and `lingxing-sales-outbound-sid-7806-2026-06.xlsx`.
- The required release audit could not run because neither `/public/_templates/scripts/release_audit.py` nor `/public/lingxing-mcp/scripts/release_audit.py` exists. This repository/template gap is recorded rather than reported as a passing audit.

## 2026-07-08

### Added Tools
- `lingxing_voice_of_buyer`
  - Official API: `POST /basicOpen/customerService/voiceOfBuyer/list`
  - Purpose: dedicated buyer voice list query for ASIN/MSKU/SKU health, NCX metrics, satisfaction status, return reason, and return badge.

### Removed Tools
- None

### Built-In Role Allowlist Changes
- `operations`: 72 -> 73
  - Added: `lingxing_voice_of_buyer`
  - Removed: None
- `minimal`: no change
- `finance`: no change

### Active Production Role Snapshot
- `codex_ads_test`: unchanged in production override.
- `operations`: 73 tools through the active `LINGXING_MCP_ROLE_TOOLS` override.

Notable production role exposure:
- `operations` includes `lingxing_voice_of_buyer` through the active `LINGXING_MCP_ROLE_TOOLS` override.

### Validation
- `python -m compileall -q lib mcp-servers skills` passed locally.
- `python -m unittest discover -s skills/zach-lingxing-openapi-client/tests -v` passed locally.
- `python -m unittest discover -s skills/zach-lingxing-mcp/tests -v` passed locally.
- `python mcp-servers/lingxing-openapi/deploy/validate_role_permissions.py` passed locally with `operations_count=73` and `finance_count=19`.
- The same compile, role validation, OpenAPI client tests, and MCP server tests passed remotely.
- Tool snapshot regenerated from `LingxingMCPApplication`.
- Production `LINGXING_MCP_ROLE_TOOLS` was updated and backed up at `/etc/lingxing-mcp/lingxing-mcp.env.backup-20260708162518`.
- `lingxing-mcp.service` was restarted; service was `active`.
- Remote loopback `tools/list` returned 73 tools for `operations`, included `lingxing_voice_of_buyer`, and showed visible `限流：` guidance.
- Remote loopback `tools/call` for `lingxing_voice_of_buyer` reached `/basicOpen/customerService/voiceOfBuyer/list` with `ok=true`, `page_count=1`, and zero rows for the narrow sid 7806 + ASIN `B0DX74Z1MR` smoke filter.

## 2026-07-08

### Added Tools
- None; this change exposes existing registered tools to additional roles.

### Removed Tools
- None

### Built-In Role Allowlist Changes
- `operations`: 67 -> 72
  - Added: `lingxing_source_transaction`, `lingxing_report_export_create`, `lingxing_report_export_query`, `lingxing_report_export_download`, `lingxing_report_export_refresh_url`
  - Removed: None
- `finance`: 15 -> 19
  - Added: `lingxing_report_export_create`, `lingxing_report_export_query`, `lingxing_report_export_download`, `lingxing_report_export_refresh_url`
  - Already present: `lingxing_source_transaction`
  - Removed: None
- `minimal`: no change

### Active Production Role Snapshot
- `codex_ads_test`: 28 tools
- `operations`: 72 tools
- `finance`: 19 tools through built-in role defaults.

Notable production role exposure:
- `operations` includes `lingxing_source_transaction`, `lingxing_report_export_create`, `lingxing_report_export_query`, `lingxing_report_export_download`, and `lingxing_report_export_refresh_url` through the active `LINGXING_MCP_ROLE_TOOLS` override.
- `finance` includes the same five tools through the built-in role defaults.

### Validation
- `python -m compileall -q lib mcp-servers` passed locally and remotely.
- `python -m unittest discover -s skills/zach-lingxing-openapi-client/tests -v` passed locally and remotely.
- `python -m unittest discover -s skills/zach-lingxing-mcp/tests -v` passed locally and remotely.
- `python mcp-servers/lingxing-openapi/deploy/validate_role_permissions.py` passed with `operations_count=72` and `finance_count=19`.
- Tool snapshot regenerated from `LingxingMCPApplication`.
- Production `LINGXING_MCP_ROLE_TOOLS` was updated and backed up at `/etc/lingxing-mcp/lingxing-mcp.env.backup-20260708152803`.
- `lingxing-mcp.service` was restarted; service was `active/running`.
- Remote loopback `tools/list` returned 72 tools for `operations` and 19 tools for `finance`; both roles included all five requested tools with visible `req/s` rate-limit guidance on report export tools.

## 2026-07-03

### Added Tools
- `lingxing_ads_sp_negative_targets_or_keywords`
- `lingxing_ads_sd_negative_targets`
- `lingxing_ads_sb_negative_keywords`
- `lingxing_ads_sb_negative_targets`
- `lingxing_ads_operation_logs`
- `lingxing_ads_update_sp_campaign`
- `lingxing_ads_update_sp_ad_group`
- `lingxing_ads_update_sp_keyword`
- `lingxing_ads_update_sp_target`
- `lingxing_ads_update_sp_product_ads`
- `lingxing_ads_add_sp_keywords`
- `lingxing_ads_add_sp_negative_keywords`
- `lingxing_ads_add_sp_negative_targets`
- `lingxing_ads_archive_sp_negatives`

### Removed Tools
- None

### Built-In Role Allowlist Changes
- `operations`: 13 -> 67
  - Added: approved advertising read tools, negative targeting read tools, `lingxing_asin_ads_daily_rollup`, selected non-hourly `lingxing_exp_ads_*` daily reports, `lingxing_ads_operation_logs`, and gated SP advertising management tools.
  - Excluded by design: hourly advertising reports, `lingxing_asin_weekly_rollup`, and `lingxing_exp_ads_aba_report`.
- `minimal`: no change
- `finance`: no change

### Active Production Role Snapshot
- `codex_ads_test`: 28 tools
- `operations`: 67 tools

Notable production role exposure:
- `operations` includes the approved advertising read tools and gated SP advertising management tools through the active `LINGXING_MCP_ROLE_TOOLS` override.
- `operations` intentionally excludes hourly advertising reports, `lingxing_asin_weekly_rollup`, and `lingxing_exp_ads_aba_report`.

### Safety Notes
- SP advertising management tools default to `dry_run=true`.
- A Lingxing write endpoint is called only when a request includes `confirm=true` and `dry_run=false`.
- Dry-run responses return the prepared request body and an execution warning without calling Lingxing.

### Validation
- `python -m unittest skills.zach-lingxing-openapi-client.tests.test_lingxing_services` passed.
- `python -m unittest skills.zach-lingxing-mcp.tests.test_mcp_server` passed.
- `python mcp-servers/lingxing-openapi/deploy/validate_role_permissions.py` passed with `operations_count=67`.
- Local operations `tools/list` returned 67 tools and excluded hourly advertising reports, `lingxing_asin_weekly_rollup`, and `lingxing_exp_ads_aba_report`.
- Tool snapshot regenerated from `LingxingMCPApplication`.
- Release audit template `../_templates/scripts/release_audit.py` was not available in the remote deployment directory, so release audit could not be run.
- Production `LINGXING_MCP_ROLE_TOOLS` was updated and backed up at `/etc/lingxing-mcp/lingxing-mcp.env.backup-20260703104448`.
- `lingxing-mcp.service` was restarted; service was `active/running`.
- Remote loopback operations `tools/list` returned 67 tools, included the new advertising management tools, had visible `req/s` rate-limit guidance, and excluded hourly advertising reports, `lingxing_asin_weekly_rollup`, and `lingxing_exp_ads_aba_report`.
- Live dry-run call to `lingxing_ads_update_sp_keyword` returned `executed=false` and warning `dry_run=true 或 confirm 未开启，未调用领星广告写接口。`

## 2026-07-02

### Added Tools
- `lingxing_multi_channel_orders`

### Removed Tools
- None

### Built-In Role Allowlist Changes
- `operations`: 12 -> 13
  - Added: `lingxing_multi_channel_orders`
  - Removed: None
- `minimal`: no change
- `finance`: no change

### Active Production Role Snapshot
- `codex_ads_test`: 31 tools
- `finance`: 15 tools
- `minimal`: 13 tools
- `operations`: 26 tools

Notable production role exposure:
- `operations` includes `lingxing_multi_channel_orders` through the active `LINGXING_MCP_ROLE_TOOLS` override.
- `lingxing_multi_channel_orders` is backed by `/order/amzod/api/orderList` and can optionally enrich records with product, logistics, return, and transaction detail endpoints.

### Validation
- `python -m compileall -q lib mcp-servers` passed.
- `python -m unittest discover -s skills/zach-lingxing-openapi-client/tests -v` passed.
- `python -m unittest discover -s skills/zach-lingxing-mcp/tests -v` passed.
- `python mcp-servers/lingxing-openapi/deploy/validate_role_permissions.py` passed.
- Tool snapshot regenerated from `LingxingMCPApplication` and active role allowlists.
- Production `LINGXING_MCP_ROLE_TOOLS` was updated and backed up at `/etc/lingxing-mcp/lingxing-mcp.env.backup-20260702170637`.
- `lingxing-mcp.service` was restarted; service was `active/running`.
- Live operations `tools/list` returned 26 tools and included `lingxing_multi_channel_orders` with visible `限流：` guidance.
- Live `tools/call` reached `/order/amzod/api/orderList`; Lingxing upstream returned `code=500 | 失败` for the small sid/date smoke request, so endpoint permission/data behavior still needs upstream-side follow-up before treating this as data-ready.

## 2026-06-30

### Added Tools
- `lingxing_amazon_listing`
- `lingxing_profit_report_order_list`
- `lingxing_refund_orders`
- `lingxing_return_analysis`

### Removed Tools
- None

### Built-In Role Allowlist Changes
- `minimal`: 12 -> 13
  - Added: `lingxing_amazon_listing`
  - Removed: None
- `operations`: 11 -> 12
  - Added: `lingxing_profit_report_order_list`
  - Removed: None

### Active Production Role Snapshot
- `codex_ads_test`: 31 tools
- `finance`: 15 tools
- `minimal`: 13 tools
- `operations`: 25 tools

Notable production role exposure:
- `operations` includes `lingxing_amazon_listing`, `lingxing_profit_report_order_list`, `lingxing_refund_orders`, and `lingxing_return_analysis` through the active `LINGXING_MCP_ROLE_TOOLS` override.
- `codex_ads_test` includes `lingxing_amazon_listing` through the active `LINGXING_MCP_ROLE_TOOLS` override.

### Validation
- `python3 -m py_compile lib/lingxing_openapi/endpoint_specs.py lib/lingxing_openapi/services.py lib/lingxing_openapi/mcp.py` passed.
- Tool snapshot regenerated from `LingxingMCPApplication` and active role allowlists.
- `lingxing-mcp.service` was restarted after adding `lingxing_profit_report_order_list`; service was `active/running`.
