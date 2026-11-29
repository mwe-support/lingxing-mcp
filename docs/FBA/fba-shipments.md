# 查询 FBA 货件

`lingxing_fba_shipments` 只读查询亚马逊 FBA 货件。默认返回货件状态、目的仓、时间、当前申报量、签收量和差额；不逐票请求详情。独立的 ERP 发货单、STA 任务和 AWD 不纳入结果。

## 查询参数

- 必填：`sids`（正整数数组）、`start_date`、`end_date`。日期为货件创建日，含开始日、不含结束日；按货件单号查询仍须提供日期。
- 可选：`shipment_ids`（最多 50 个精确单号）、`shipment_statuses`、成对的 `updated_start_date` / `updated_end_date`（同为左闭右开）。
- `limit` 默认 50，最大 100；需续页时保持筛选条件不变，使用 `meta.next_offset`。分页按上游货件列表的原始记录数推进；`upstream_total` 可能包含已从结果排除的 AWD，当前页排除数量见 `skipped_awd`。
- `include` 支持 `items`（货件商品）、`sta_detail`（STA 送达时段和详细商品）、`boxes`（装箱及 STA 托盘）、`receipts`（到货流水）。后三项要求指定 1 至 10 个货件单号，且全部匹配项必须在第一页内。

```json
{
  "sids": [101],
  "start_date": "2026-11-01",
  "end_date": "2026-11-29",
  "shipment_ids": ["FBAEXAMPLE"],
  "include": ["items", "boxes", "receipts"]
}
```

## 数据来源与边界

| 结果 | 官方接口 |
| --- | --- |
| 货件列表、摘要和商品 | [查询货件列表](https://apidoc.lingxing.com/new/api-docs/FBA/FBAShipmentList/) |
| STA 详情 | [查询货件详情](https://apidoc.lingxing.com/new/api-docs/FBA/ShipmentDetailList/) |
| 非 STA 装箱 / STA 装箱 | [常规装箱](https://apidoc.lingxing.com/new/api-docs/FBA/BoxInfo/) / [STA 装箱](https://apidoc.lingxing.com/new/api-docs/FBA/ListShipmentBoxes/) |
| 到货流水 | [查询FBA到货接收明细](https://apidoc.lingxing.com/new/api-docs/FBA/FBAReceivedInventory/) |

- 列表与展开数据按已验证的 SID 和货件单号关联。实测精确单号查询可以返回不在请求 SID 内的记录，网关拒绝整个结果，不执行明细查询。
- 同一单号出现在多个店铺时，不查询无法独立确认归属的非 STA 装箱和到货流水；会保留货件摘要，并返回 `ambiguous_shipment_id`。STA 装箱按列表返回的内部货件 ID 匹配。STA 亚马逊箱号 `boxId` 与本地箱号 `localBoxId` 分开返回。
- 到货接口返回的 SID 不能证明货件归属。只保留已验证单号的流水，按 `unique_md5 + unique_index` 去重，保留负数调整。流水净额 `net_received` 与列表签收量 `quantity_received` 分开；没有流水时净额为 `null`。
- 明细返回 `count`、`rows` 和 `truncated`；每个列表最多预览 50 条，流水净额按全部已匹配记录计算。选查部分超时或响应格式异常时，该部分为 `null` 并附警告，不影响已取得的货件摘要。必需的数组缺失或格式异常不会当作空列表；成功但无记录则返回空数组。常规装箱没有提供可选的箱内商品字段时，该箱的 `items` 为 `null`。不会回传原始响应、详细地址、手机号或邮箱。
- 内置 `operations` 可见。部署若使用显式 `LINGXING_MCP_ROLE_TOOLS`，需将工具名加入 `operations` 列表。其他内置角色不变；`restricted_operations` 暂不开放，即使配置覆盖也不开放。
