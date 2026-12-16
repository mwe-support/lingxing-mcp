# 多平台结算利润：订单明细

默认关闭，独立于已运行的店铺汇总。只向 `finance` 的有效 HTTP 成员提供 `lingxing_multiplatform_settlement_profit_order_details`，运营与其他角色不增加工具。

| 操作 | 参数与结果 |
| --- | --- |
| `query` | 指定 `platform`（`tiktok`、`shopify`、`walmart`）、`store_id`（字符串）、`start_date`、`end_date`，按结算日期最多 31 天。可传 `page_size`（默认 20，最多 50）。续页只传 `action=query` 和 `cursor`，游标有效期 15 分钟。 |
| `export` | 指定日期，`scope=stores` 加 `stores=[{platform,store_id},...]`，或明确 `scope=all_authorized`。服务端按平台和每批最多 20 家店铺分页，最多 2 万行、25 MiB，超限或无法核对完整性不生成文件。 |
| `status` | 指定 `job_id`。完成后返回记录数、平台、同源下载路径和到期时间，不返回逐条明细 JSON。 |

同一财务成员的相同在运行请求复用作业号。网关只保留有界队列和文件；导出时限 15 分钟，完成的文件最长保留 24 小时，网关重启后旧作业号和文件失效。下载复用现有 `GET /mcp`，作业号放在 `X-Mcp-Export-Job` 请求头，不放在 URL，必须用发起成员的 Bearer 鉴权。Codex 可用下述本地脚本，读取已配置的环境变量，不传 Token 参数或裸链接：

```text
python scripts/download_mcp_finance_order_export.py JOB_ID --output settlement-order-details.xlsx
```

## 口径与保护

`POST /basicOpen/finance/settlement/profitList` 固定 `summaryField="1"`、`queryMode=2`、`dateRangeType=0`。验证逐行店铺范围、日期、币种和行标识；同单多个合法结算行保留。查询只返回核心白名单字段；Excel 也不含买家信息和原始响应。金额保留上游符号、原币种及可用精度，订单号按文本写入。多页导出复核行数、重复行、首尾页变化；不承诺上游时点冻结。当前列是待对账的最小字段集，不声称复刻 ERP 网页导出。

读取、排队、分页发送、发布和下载都会检查 ERP 授权；文件绑定发起 MCP 成员、ERP UID 与全部店铺范围。同 UID 的另一个成员不能下载。授权丢失时拒绝后续发送或下载；已下载到客户端的文件不能撤回。日志不记录明细、凭据、下载路径或作业号。

## 上线门槛

1. 逐平台核对 ERP 脱敏导出样表，确认行粒度、退款/无源单、字段语义和同币种金额。未对账的平台不启用。
2. 通过分页、重复/漂移、权限撤销、文件过期和下载隔离测试；切换前确认公开 MCP 入口支持 `GET /mcp`，切换后验证请求头转发和成员下载。
3. 生产服务同时具备已核验的多平台目录授权后，才配置 `LINGXING_MCP_FINANCE_ORDER_DETAILS_ENABLED=1`、`LINGXING_MCP_FINANCE_ORDER_DETAILS_PLATFORMS`（只填已验收的平台名称，以逗号分隔）及 `LINGXING_MCP_FINANCE_ORDER_DETAILS_SPOOL`（服务可写但其他用户不可访问的 systemd 运行目录，重启时清理）。未通过门槛保持开关关闭。
