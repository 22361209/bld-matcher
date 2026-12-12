# Product And Inquiry API v1

本合同供 OpenClaw、Hermes、WorkBuddy、MCP 适配器和内部脚本使用。所有请求使用管理员生成的 Bearer API Key；完整机器合同以 `GET /api/v1/openapi.json` 和 `contracts/openapi-v1.json` 为准。

新 Key 默认只勾选 `api:read`，可查看 API 基本信息与接口文档。管理员按需勾选业务权限。已有 Key 和兼容令牌继续沿用原授权。

## Product Search

```http
GET /api/v1/products/search?oe=55270-2Z000&status=active&limit=50&offset=0
Authorization: Bearer <key>
```

查询产品需要 `products:read`，响应包含目录含税单价 `price_cny`。修改含税单价需另行授权 `products:write`。

可用查询参数：

- `q`：兼容产品目录主搜索，匹配 BLD、品牌或车型。
- `bld`：BLD、品牌或车型查询。
- `oe`：标准化 OE/品牌号码查询；传入后优先于 `bld`。
- `series`、`model`：品牌和车型过滤。
- `status`：`active`、`inactive` 或 `all`。
- `limit`：1 至 200；`offset` 从 0 开始。

响应只包含稳定产品字段，不包含服务器图片路径或数据库实现字段。

## Product Price

`POST /api/v1/products/{product_id}/price` 需要 `products:write` 和 `Idempotency-Key`。请求体携带查询结果中的 `expected_updated_at` 与新的 `price_cny`。单价必须是 0 到 10,000,000 之间的有限数字，写入时按十进制四舍五入到分，例如 2.675 元保存为 2.68 元。读取历史产品时仍可返回原有的高精度单价。版本过期会返回 `412 product.version_conflict`。

## Product BLD NO. Rename

```http
POST /api/v1/products/K6009A/rename
Authorization: Bearer <key>
Idempotency-Key: product-rename-20260727-001
Content-Type: application/json

{
  "new_bld_no": "K6009C"
}
```

Scope：`products:admin`。默认生成的 API Key 不包含此 Scope，需在管理后台显式勾选。

将产品的 BLD NO. 迁移为新值，并在同一事务内级联更新人工映射、客户价格记录和报价记录中的 BLD NO.，同步重命名产品图片与图纸文件；操作前服务器自动备份数据库。该操作仅限管理员级别的调用方使用。

成功响应 `data` 示例：

```json
{
  "old_bld_no": "K6009A",
  "new_bld_no": "K6009C",
  "counts": {
    "products": 1,
    "aliases": 0,
    "customer_price_records": 2,
    "quote_records": 5
  }
}
```

错误：

- `product.rename.invalid`（400）：旧 BLD NO. 不存在、目标 BLD NO. 已存在或新旧相同。
- `auth.insufficient_scope`（403）：Key 没有 `products:admin`。

## Inquiry Analysis

```http
POST /api/v1/inquiries/analyze
Authorization: Bearer <key>
Idempotency-Key: inquiry-analyze-20260711-001
Content-Type: application/json

{
  "numbers": ["55270-2Z000", "K6004LB"],
  "price_mode": "net",
  "rows_limit": 200,
  "unmatched_limit": 100
}
```

号码匹配保留人工映射。输入完整 BLD 时优先匹配原编号。多个产品的编号去掉标点后相同且原编号无法区分，或同一 OE 指向不同型号时，结果提示人工确认，不会用目录中的第一条给出单价。仅末尾状态字母 A–E 不同的同型号沿用状态优选。

单个 K 开头的号码与批量查询采用相同匹配顺序，包括完整型号和品牌别名。未命中时再查 BLD 片段。单个四位纯数字仍优先作为 BLD 片段查询。响应的 `rows_limit` 只限制返回的明细数，Excel 包含全部匹配行。

运行询价需要 `inquiries:run`，该权限包括含税、未税和美金价模式。也可以使用 `text` 传入逗号、分号、斜杠、换行或空格分隔的号码。`numbers` 与 `text` 至少有一项。

价格模式：

- `none`：不计算导出价。
- `tax`：含税单价。
- `net`：`含税单价 / 1.1` 四舍五入到整数。
- `usd`：`含税单价 / (1.1 × exchange_rate)` 换算完成后按十进制四舍五入到两位，必须提供大于 0 的有限汇率。例如 80.19 元按 7.2 计算得 10.13 美元，与导出的 Excel 及写入报价的单价一致。

分析不会生成文件，`data.artifact` 为 `null`。响应行与网页快速查询、Excel 流程和旧内部接口来自同一 `InquiryService`。

## Inquiry Export

```http
POST /api/v1/inquiries/export
Authorization: Bearer <key>
Idempotency-Key: inquiry-export-20260711-001
Content-Type: application/json

{
  "numbers": ["55270-2Z000"],
  "source_name": "上海客户询价",
  "price_mode": "tax"
}
```

Scope：`inquiries:run`。成功返回 `201`，`data.artifact` 示例：

```json
{
  "id": "art_random",
  "filename": "re260711_上海客户询价.xlsx",
  "content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "size_bytes": 6234,
  "sha256": "hex-checksum",
  "expires_at": "2026-07-12 14:30:00",
  "download_url": "/api/v1/artifacts/art_random"
}
```

响应不会出现 `output_path`、`source_path` 或其他本机绝对路径。同一个 Principal、端点、请求正文和 `Idempotency-Key` 重试时返回同一个 artifact ID。

## Artifact Download

```http
GET /api/v1/artifacts/{artifact_id}
Authorization: Bearer <key>
```

Scope：`artifacts:read`。必须使用创建 artifact 的同一 Principal；其他 Key、过期记录或不存在的 ID 都返回稳定错误 `artifact.not_found`。成功响应为二进制附件，包含 `Digest` 和 `Cache-Control: private, no-store`。

## Compatibility

旧 `/api/internal/inquiry/*` 继续使用原请求和响应，包括只供兼容消费者使用的绝对 `output_path`。新集成不得依赖该字段，应迁移到 v1 artifact。旧接口与 v1 的 BLD/OE/品牌号匹配结果由消费者合同测试保持一致。
