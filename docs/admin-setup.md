# 管理员执行清单

这份文档是给实施人、超级管理员和服务器管理员看的。  
目标很简单：把领星 MCP 的访问链路先跑通。

默认目标人群是：

- 技术型卖家
- AI 协作用户
- 需要给团队共享领星数据的实施人

---

## 你需要准备什么

至少要有这三类权限或资源：

1. **领星超级管理员**
   - 用来操作开放接口、白名单和 API 账号
2. **一台固定出口云服务器**
   - 用来承接团队共享模式的 HTTP gateway
3. **本地客户端**
   - 用来做健康检查和最终接入

---

## 固定 checklist

真正落地时，你可以按这三段来执行：

1. **领星侧**
   - 超级管理员登录
   - `设置 -> 业务配置 -> 基础 -> 开放接口`
   - 添加白名单 IP
   - 添加 API 账号
   - 获取 `APP ID / AppSecret`
2. **腾讯云侧**
   - 购买 `CVM`
   - 推荐 `2核4G + Ubuntu 22.04 + EIP`
3. **服务器侧**
   - 配置环境变量
   - 启动 gateway
   - 初始化 tokens
   - 做 `healthz / smoke_check`

---

## 第 1 步：在领星后台开通开放接口

请使用 **超级管理员账号** 登录领星后台，然后进入：

`设置 -> 业务配置 -> 基础 -> 开放接口`

你需要完成：

1. 添加固定出口服务器的 IP 白名单
2. 添加 API 账号
3. 记录 `APP ID`
4. 记录 `AppSecret`

### 建议做法

- 如果你只是先跑通整条链路，可以先给较宽的只读权限
- 验证通过后，再按实际需求收缩权限

---

## 第 2 步：准备固定出口服务器

推荐默认值：

- 腾讯云 `CVM`
- `2核4G`
- `Ubuntu 22.04 LTS`
- 基础带宽即可
- 长期团队共享建议绑定 `EIP`

如果你还没买服务器，直接看：

- [tencent-cloud-buying-guide.md](./tencent-cloud-buying-guide.md)

---

## 第 3 步：在服务器上准备运行环境

通常至少要准备：

- `LINGXING_APP_ID`
- `LINGXING_APP_SECRET`
- `LINGXING_TOKEN_CACHE_FILE`
- `LINGXING_MCP_TOKENS_FILE`

建议把这些值写进服务端专用环境文件，不要散落在命令历史里。

---

## 第 4 步：启动 HTTP gateway

最小启动方式：

```bash
python3 mcp-servers/lingxing-openapi/http_server.py --host 127.0.0.1 --port 8099 --tokens-file /etc/lingxing-mcp/tokens.json
```

推荐生产用法是结合：

- `deploy/install_gateway_on_ubuntu.sh`
- `deploy/deploy_gateway_via_ssh.sh`
- `lingxing-mcp.service.template`

如通过 Cloudflare Tunnel 对外提供服务，使用固定版本、HTTP/2 和 token-file 部署方式，参见 [cloudflare-tunnel.md](./cloudflare-tunnel.md)。

---

## 第 5 步：初始化成员令牌

初始化令牌文件：

```bash
python3 mcp-servers/lingxing-openapi/deploy/manage_tokens.py --tokens-file /etc/lingxing-mcp/tokens.json init --id admin --description "Gateway admin bootstrap token"
```

新增成员令牌：

```bash
python3 mcp-servers/lingxing-openapi/deploy/manage_tokens.py --tokens-file /etc/lingxing-mcp/tokens.json add --id alice-mac --description "Alice MacBook"
```
Role notes:

- `minimal` is the default role and uses the built-in least-privilege role allowlist.
- Existing tokens without `role` are treated as `minimal`.
- Use `--role operations` or `--role finance` when adding role-specific users. Do not assign the legacy `restricted_operations` alias to new records.
- Use `set-role` to change a role without rotating the token. Every role always includes `lingxing_health_check`, `lingxing_smoke_check`, and `lingxing_rate_limit_policy`.
- For `operations` and `finance` members, follow the [ERP-scoped member setup](#erp-scoped-members) before rollout. Use the `operations` key, not a legacy alias, for operations tool overrides.

### ERP-scoped members

1. Confirm each member-to-ERP UID mapping before adding `lingxing_uid` to the root-owned token file. Keep disabled members disabled. The file remains the authority for tokens, local status, and UID bindings; editing Notion does not automatically grant access. Existing `allowed_sids` and `allowed_profile_ids` are not fallback grants in the HTTP gateway.
2. The same gateway runs separate background tasks for account/store scope (default five minutes) and the seller advertising catalog (default ten minutes). The ad task only uses a valid cached ERP token; when none is available it checks the local cache again without making a token request. Account/store polling does not wait for ad pagination or for the ad task to refresh a token. The ad poll has a 60-second request budget and a 20-page cap; it cannot publish an incomplete catalog or grant deleted or unknown Profile states. Each call intersects authorized SIDs with cached SID/Profile pairs, so a store revocation also removes its Profile on the same store poll. Store scope does not prove ERP module, field, campaign, or Listing rights.
3. `LINGXING_MCP_ERP_SCOPE_REFRESH_SECONDS`, `LINGXING_MCP_ERP_AD_ACCOUNTS_REFRESH_SECONDS`, and `LINGXING_MCP_ERP_SCOPE_MAX_AGE_SECONDS` default to 300, 600, and 900. Snapshot age is independent; expiration or a missing snapshot grants no permissions of its kind. A failed advertising poll clears Profile grants. Both tasks back off from failure completion and honor a longer HTTP `Retry-After`, without extending snapshot lifetime. The gateway rechecks the call's SID/Profile after waiting for the rate limiter, before sending to ERP and again before returning data. It cannot undo a request already sent.
4. Keep `LINGXING_OPENAPI_RATE_LIMIT_ENABLED` enabled. Background and foreground traffic share process-wide endpoint buckets, normally one request per second for each of the three metadata endpoints. An HTTP 429 with `Retry-After` also pauses the affected endpoint in this process. An omitted Profile must resolve to a unique permitted cached pair. Resolving a Profile never fetches the advertising directory. Explicit account queries and smoke diagnostics still call their upstream endpoints. Other hosts do not share this process's limiter.
5. For Amazon report exports, create using a single authorized `sid`; keep the returned `task_id`. Query with that identifier and the same SID; keep the returned `report_document_id` when ready. Download uses the task or document identifier and the same SID. Refresh uses the document identifier and the same SID. The gateway derives seller, region, and marketplace from the SID; it rejects caller overrides, direct input URLs, and raw identifiers from other workflows. Identifiers are bound to member ID, ERP UID, store and type, and are checked against current gateway scope every time. An App Secret change invalidates existing identifiers. A previously issued upstream download link follows its upstream expiration.

Order details and local product costs remain shared after the member check. FBA shipment access belongs to the operations role, while report export is available to both roles; ERP scope does not add tools to a role that did not already have them.

Product search reuses the shared catalog but validates each returned ASIN and price/name source against the selected SID scope; unverified records do not participate in matching. Multi-channel orders validate each list row before requesting details and verify returned detail ownership. If transaction rows do not match the requested store, the entire transaction detail and its total are withheld. Advertising smoke checks with a revoked or expired Profile withhold the result. ASIN daily and weekly advertising rollups accept an explicit `profile_id` when needed to choose between authorized Profiles for a store.

For ERP-scoped members, upstream failures use fixed messages and only local allowlisted symbolic codes or numeric codes of at most eight ASCII digits, plus a validated numeric retry delay. Numeric codes are format-checked, not individually allowlisted. The gateway does not return the upstream body, endpoint URL or raw diagnostics, including errors from shared catalogs and partial tool warnings. Use the audit ID and safe error code to investigate; do not add raw responses to logs. The advertising smoke account count is projected again against the same final authorization snapshot used to validate the selected Profile.

---

## 第 6 步：做最小验证

建议按这个顺序：

1. 服务器本机 `healthz`
2. `lingxing_health_check`
3. `lingxing_rate_limit_policy`
4. `lingxing_smoke_check`

只要前两步没通，就不要急着排更高层的业务问题。

---

## 第 7 步：验证审计日志

生产服务默认把紧凑审计日志写入独立的 `lingxing-mcp` journal namespace，最长保留 30 天且最多占用 256MB：

```bash
journalctl --namespace=lingxing-mcp -u lingxing-mcp.service --since "10 minutes ago" -o cat
```

调用一次 `tools/list` 或 `tools/call` 后，应出现一条 `event=mcp_audit` 的 JSON 日志。日志不应包含 token、参数值或响应正文。字段定义和查询方法见 [mcp-audit-logging.md](./mcp-audit-logging.md)。

---

## 管理员最容易漏掉的点

### 1. 白名单 IP 加错

请确认领星里加的是 **固定出口服务器真正出去的公网 IP**，不是你本机 IP。

### 2. API 账号有了，但权限不够

如果始终卡在核心接口，可以先临时放宽只读权限验证，再回收。

### 3. 服务器有公网 IP，但不是长期稳定出口

短期验证可以先用当前公网 IP。  
长期团队共享，仍然更推荐 `EIP`。

---

## 安全提醒

> [!WARNING]
> 管理员尤其要避免泄露：
>
> - 真实 `APP ID`
> - 真实 `AppSecret`
> - 真实 Bearer
> - 真实 `tokens.json`
> - 真实服务器公网 IP
>
> 如果怀疑泄露，优先轮换 API 账号和成员令牌，再继续接入。
