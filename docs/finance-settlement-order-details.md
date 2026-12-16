# 多平台结算利润：订单明细

默认关闭，独立于已运行的店铺汇总。只向 `finance` 的有效 HTTP 成员提供 `lingxing_multiplatform_settlement_profit_order_details`，运营与其他角色不增加工具。

| 操作 | 参数与结果 |
| --- | --- |
| `query` | 指定 `platform`（`tiktok`、`shopify`、`walmart`、`ebay`、`aliexpress`）、`store_id`（字符串）、`start_date`、`end_date`，按结算日期最多 31 天。可传 `page_size`（默认 20，最多 50）。续页只传 `action=query` 和 `cursor`，游标有效期 15 分钟。 |
| `export` | 指定日期，`scope=stores` 加 `stores=[{platform,store_id},...]`，或明确 `scope=all_authorized`。服务端按平台和每批最多 20 家店铺分页，最多 2 万行、25 MiB，超限或无法核对完整性不生成文件。 |
| `status` | 指定 `job_id`。完成后返回记录数、平台、同源下载路径和到期时间，不返回逐条明细 JSON。 |

同一财务成员的相同在运行请求复用作业号。网关只保留有界队列和文件；导出时限 15 分钟，完成文件合计最多 100 MiB、最长保留 24 小时，网关重启后旧作业号和文件失效。下载复用现有 `GET /mcp`，作业号放在 `X-Mcp-Export-Job` 请求头，不放在 URL，必须用发起成员的 Bearer 鉴权。Codex 可用下述本地脚本，读取已配置的环境变量，不传 Token 参数或裸链接：

```text
python scripts/download_mcp_finance_order_export.py JOB_ID --output settlement-order-details.xlsx
```

## 口径与保护

`POST /basicOpen/finance/settlement/profitList` 固定 `summaryField="1"`、`queryMode=2`、`dateRangeType=0`。验证逐行店铺范围、日期、币种和行标识；同单多个合法结算行及无订单号费用行均保留。查询只返回核心白名单字段；Excel 按提供的 ERP 订单样表排列 51 列与双层表头，不含买家信息和原始响应。金额保留上游符号、原币种及可用精度，订单号和 MSKU ID 按文本写入。多页导出复核行数、重复行、首尾页变化；不承诺上游时点冻结。

2026 年 11 月的核对覆盖五平台 17 家店铺和 857 条结算行：原三平台 729 行，eBay 88 行，AliExpress 40 行。订单 API 按行核对 ERP 订单导出的交易类型、日期、币种、订单、商品信息和 40 个金额/数量/比率字段，在 ERP 显示精度上相符。AliExpress 使用实测通过的 `10005`，不含其他托管模式，也不回退旧接口。不要用店铺汇总的利润或采购成本倒推订单金额。现有店铺汇总仍只支持 TikTok、Shopify、Walmart。

读取、排队、分页发送、发布和下载都会检查 ERP 授权；文件绑定发起 MCP 成员、ERP UID 与全部店铺范围。同 UID 的另一个成员不能下载。授权丢失时拒绝后续发送或下载；已下载到客户端的文件不能撤回。日志不记录明细、凭据、下载路径或作业号。

## 上线门槛

1. 逐平台核对 ERP 脱敏导出样表，确认行粒度、退款/无源单、字段语义和同币种金额。未对账的平台不启用。
2. 通过分页、重复/漂移、权限撤销、文件过期和下载隔离测试；切换前确认公开 MCP 入口支持 `GET /mcp`，切换后验证请求头转发和成员下载。
3. 生产服务同时具备已核验的多平台目录授权后，才配置 `LINGXING_MCP_FINANCE_ORDER_DETAILS_ENABLED=1`、`LINGXING_MCP_FINANCE_ORDER_DETAILS_PLATFORMS`（只填已验收的平台名称，以逗号分隔）及 `LINGXING_MCP_FINANCE_ORDER_DETAILS_SPOOL`（服务可写但其他用户不可访问的 systemd 运行目录，重启时清理）。未通过门槛保持开关关闭。

服务器配置示例见 [systemd drop-in](../mcp-servers/lingxing-openapi/deploy/finance-order-details.service.conf.example)。停用该 drop-in 并重启服务可关闭订单工具，不影响现有店铺汇总。既有账户、不含订单工具的角色和生产角色覆盖配置均不需要修改。

扩展平台时，用 `scripts/prepare_finance_settlement_catalog.py --extend-existing <原身份文件> --platform ebay --platform aliexpress --output <新暂存文件>` 生成候选目录。复核原身份均未修改，另存为 `/etc/lingxing-mcp/finance-settlement-order-v2-shops.json`，随已验收代码通过订单 drop-in 切换；保留原身份文件供回退。目录不会为任何账号新增 ERP 店铺授权。
