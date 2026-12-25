# BLD 业务 API v1

所有路径以 `/api/v1` 开头。先用 `api:read` 读取入口和 `/openapi.json`。每次调用使用同一集成的 Bearer Key。下面列出的权限须同时具备。网页账号和机器密钥分别授权。

新增功能不会自动授权给已有密钥。管理员可在「内部 API Key」列表中核对名称和遮罩标识，点击「编辑权限」增减有效密钥的授权。保存后，使用该密钥的所有调用方从下次请求起采用新权限，密钥和到期时间不变。例如，已有 `api:read` 的调用方只需再勾选「查看完整成本单和明细」（`costs:read`）即可查询已有成本单。若只想授权给某个调用方，请为它单独生成密钥。

所有 POST 请求都要用 JSON 和 8 至 128 位 `Idempotency-Key`。仅重试原请求时复用原键和原始请求内容。修改数据、预览和确认分别用不同的键。成功结果在 `data` 下。401 请检查密钥及到期时间，403 检查范围，409 重新读取版本或重新预览，422 核对字段。不要自动覆盖并发改动。列表的 `q` 为可选关键字，`page` 从 1 开始。金额用十进制字符串，避免在客户端转换成浮点数。

## 产品

| 接口 | 范围 | 用法 |
| --- | --- | --- |
| GET /products/{product_id}/packaging | packaging:read | 返回 BLD、revision 和六个文本字段 |
| POST 同上 | packaging:read、packaging:write | 提交 revision 和 fields，仅更新提交项，空串清空 |
| GET /products/{product_id}/codes | products:read | 取得原号、BLD 和产品 revision。该权限也允许查目录单价 |
| POST /products/codes | products:read、codes:append | 提交 bld_no、revision、kind 和单个 code，kind 为 oe 或 brand_code |
| GET /product-options | options:read | 返回 rows 及词表 revision，包括引用、已合并项和历史译名冲突 |
| POST /product-options | options:read、options:write | 按一个类别完整提交，旧键不变 |

例如只修改装箱量和外箱尺寸

```json
{"revision":"读取的版本","fields":{"carton_quantity":"20","carton_dimensions":"40×30×20"}}
```

包装其余字段为 product_net_weight、carton_gross_weight、inner_bag_dimensions、piece_volume。普通产品查询和询价不返回包装信息。

双语选项 kind 取 brand、item、product_status。把该类尚未合并的行依显示顺序提交到 rows。每行只传 id、en、zh、active、merged_into 和 confirm_translation。新增行 id 为 null。合并用目标 id。存在冲突时先向用户核实译名才传 confirm_translation=true。删除项从 rows 移除并把 id 放入 deleted_ids。已有关联的条目不能直接删除。

## 成本、采购与管件

| 接口 | 范围 | 用法 |
| --- | --- | --- |
| GET /costs、/costs/{record_id}、/costs/categories | costs:read | 完整汇总、单据明细、可用类别 |
| GET /costs/references?q=编码、/costs/weights?q=编码 | costs:read、costs:write | 选择零件、管件或组件来源。取重使用 weights 的候选 token 填入 weight_choice |
| POST /costs/preview、/costs、/costs/{record_id} | costs:read、costs:write | 试算、新建、按 version 修订 |
| POST /costs/refresh/preview、/costs/refresh/confirm | costs:read、costs:write | 按已保存来源更新，确认需另传预览 token |
| GET /costs/material-prices，POST 其下 /preview、/confirm | costs:read、materials:prices | 当前价及历史，按 grade、price 预览，确认另传 digest |
| GET /costs/parts、/costs/parts/{part_id}、/costs/parts/supplier-choices | parts:read | 零件列表含类别、零件报价历史、供应商抬头 |
| POST /costs/parts、/costs/parts/categories | parts:read、parts:write | 新增或维护零件、采购报价及类别 |
| GET /costs/suppliers | suppliers:read | 含联系人、电话、邮箱 |
| POST /costs/suppliers | suppliers:read、suppliers:write | 维护供应商 |
| GET /tube-costs、/tube-costs/{item_id} | tubes:read | 查询未借用的来源管件，详情含 revision |
| POST /tube-costs/{item_id}、/tube-costs/preview、/tube-costs/confirm | tubes:read、tubes:write | 单件维护、批量预览和确认 |

成本单示例

```json
{"code":"EXAMPLE-01","kind":"ball","items":[{"category":"球头组件","name":"球销","mode":"fixed","amount":"10.225"}]}
```

kind 支持 arm、ball、bushing。提交完整明细，修订保留原行 id 并传单据 version。试算原单须同时提供 id 和 version。明细只传 CostLine 定义的可编辑字段，不能直接回传读取结果中的计算值及内部快照。按件用 unit、unit_price、quantity。引用价格时核实候选，保留 cost_source、精确分数和对应编码，明确选择后传 part_price_mode=selected。试算不保存。来源更新的 scope 取 sheet 时传 id 和 version，取 all 时不传两者。检查受影响型号、受阻项目及估算后才确认。

零件、类别和供应商新增时省略 id、version，修改时两者都要传。零件的 price 对象用 supplier_id、unit_price 和可选 effective_date 追加报价。不要用报价历史覆盖采购记录。疑似重名需检查 error.details.similar 并由用户确认后才传 confirmed_similar。

管件单件修改传 revision、material_attribute。外购填写 purchase_price，委外加工填写 raw_price 和 processing_fee。批量调价预览传 q、raw_price，空 q 代表全部。核对 rows 再提交相同条件及 digest。单价维护不自动改写既有成本单。成本类别配置、整账接入和跨机同步沿用受控网页流程。

## 手工合同

`POST /contracts/generate` 同时要求 contracts:generate、contracts:issue。下载另需 artifacts:read。用户明确确认后才生成。销售合同用 sales、customer_name，采购合同用 purchase、supplier_name。采购使用 CNY。仅手工录入，不接受来源报价、文件路径或操作人。报价转合同继续通过网页核对来源。

```json
{"kind":"purchase","contract_no":"PO-DEMO","supplier_name":"示例供应商","items":[{"product_code":"EXAMPLE-01","quantity":"5","unit_price":"12.345"}]}
```

使用返回的 data.artifact.download_url 在有效期内以同一密钥下载，核对 size_bytes 和 sha256。不得将密钥放入 URL。

合同下载凭据过期后，原件继续按合同保留策略管理。
