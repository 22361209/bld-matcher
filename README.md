# BLD 询价处理系统

一个用于局域网内部使用的 Flask 系统，主要处理客户询价 Excel 匹配、产品目录维护、生产料单生成、账号权限、操作日志和系统更新记录。

## 新接手先读

为减少 Codex 压缩上下文后的负担，项目说明拆成短版和历史档案：

- `AGENTS.md`：必须遵守的操作规则，例如 NAS sudo 必须用可见 Terminal、超过 5 分钟先问、不要覆盖运行数据。
- `PROJECT_CONSTITUTION.md`：架构、页面、数据、安全、API 和变更治理硬规则。
- `docs/governance/enforcement-matrix.md`：每条硬规则当前由什么检查、测试或后续门禁负责。
- `PROJECT_BRIEF.md`：当前项目状态、关键路径、数据归属和部署流程。
- `changes/*.json`：系统更新事实来源；`项目交接说明.md` 仅保留详细历史。

## 本机启动

Mac mini 日常通过 Docker Desktop 管理。在 Containers 中展开 `bld-local` 项目，点击 `bld-matcher-local` 容器的启动、停止或重启按钮即可。保持项目目录及其运行数据目录原位。

```bash
bash tools/docker_local.sh start
bash tools/docker_local.sh status
bash tools/docker_local.sh logs
```

首次部署或代码更新使用 `bash tools/docker_local.sh update`；它会先完成项目检查和构建，再停止本机服务、备份、迁移并启动。完整步骤、备份和回退说明见 [本机 Docker Desktop 运维](docs/operations/local-docker.md)。该操作可能超过 5 分钟，AI 执行前遵循 `AGENTS.md` 的长操作规则。

本机专用 `compose.local.yml` 通过显式参数调用，NAS 的 `docker-compose.yml` 和发布流程保持独立。镜像内安装 Linux 版 Python 依赖；开发和项目检查继续使用锁定的本机 Python 3.12 环境（`uv sync --frozen`）。

`requirements.txt` 由 `uv.lock` 生成，供 Docker 和兼容安装流程使用，不要手工维护依赖版本。

默认访问地址：

```text
http://127.0.0.1:5055/
```

### macOS 本机启动器

原生模式作为明确选择的回退方式保留。先停止 Docker 的 `bld-matcher-local` 容器，再通过 `bash tools/restart_local_5055.sh` 或安装到“应用程序”文件夹的 `BLD` 启动器启动；两者复用同一套逻辑。它只负责通过 Terminal 启动当前工作区里的 5055 服务并打开浏览器，不用于 NAS。再次启动会先停止同一工作区的旧 5055 服务，并只在对应 Terminal 已空闲时精确关闭该窗口；若 5 秒内仍有前台任务，启动器会保留窗口而不会强行关闭或弹出终止进程提示。其他目录或 Docker 占用 5055 时不会停止它。启动日志写入 `logs/bld-local-5055.log`。

```bash
bash tools/install_bld_launcher.sh
```

启动器资料保存在 `tools/`：

- `tools/start_local_5055.applescript`：启动 5055 的 AppleScript 模板
- `tools/restart_local_5055.sh`：命令行和 BLD.app 共用的本机 5055 重启入口
- `tools/bld_launcher.applescript`：BLD.app 的薄包装模板
- `tools/BLD.icns`：BLD 启动器图标

换电脑或移动项目目录后，重新运行安装脚本即可重建 `/Applications/BLD.app`。

默认管理员账号(首启会自动创建):

```text
账号：007
密码：必须通过环境变量 DEFAULT_ADMIN_PASSWORD 显式设置
```

**首次部署前必须通过 `.env` 或环境变量设置 `DEFAULT_ADMIN_PASSWORD` 为强密码，否则空数据库会拒绝启动。** 已经存在的管理员不会被环境变量覆盖，也不会因密码哈希兼容处理而被自动改密。

## 配置

项目会自动读取根目录下的 `.env` 文件，也可以直接使用环境变量。可参考 `.env.example`：

- `SECRET_KEY`：Flask 会话密钥,**必须**改成随机长字符串,否则在 `APP_DEBUG=0`(生产)模式下会拒绝启动。可用 `python -c "import secrets; print(secrets.token_urlsafe(48))"` 生成
- `DEFAULT_ADMIN_USERNAME` / `DEFAULT_ADMIN_PASSWORD`:首次启动创建管理员时使用,部署前覆盖
- `MAX_UPLOAD_MB`：普通上传文件大小限制，默认 `20`
- `PRODUCT_SYNC_MAX_UPLOAD_MB`：同步类数据包（产品数据同步、业务数据同步）上传大小限制，默认 `512`
- `PRODUCT_IMAGE_REQUEST_MAX_UPLOAD_MB` 限制一次产品保存的总上传大小，默认 `160`。单张产品图片仍固定按 30 MB 校验。
- `APP_HOST`：本机启动监听地址，默认 `127.0.0.1`
- `APP_PORT`：本机启动端口，默认 `5055`
- `BLD_DATA_DIR`：数据目录，默认 `data`
- `BLD_UPLOAD_DIR`：上传目录，默认 `uploads`
- `BLD_OUTPUT_DIR`：输出目录，默认 `outputs`
- `INTERNAL_API_TOKEN`：可选应急 fallback；日常在网页“内部 API Key”页面生成 Key。完整 Key 只在创建时显示一次，之后仅显示遮罩并支持单条停用；`/api/internal/*` 始终需要 `Authorization: Bearer <token>`

## 目录说明

- `app.py`：应用入口和全局配置
- `app/routes/`：页面路由，按功能拆分
- `app/database.py`：数据库访问和业务数据写入
- `app/migrations.py`：数据库结构迁移
- `app/excel_io.py`：询价 Excel 读写
- `app/drawings.py`：PDF 图纸上传、替换归档和询价图纸包
- `app/material_sheet.py`：生产料单生成
- `templates/`：页面模板
- `static/`：样式和产品图片
- `data/`：运行数据目录，业务 Excel、SQLite 数据、PDF 图纸和上传图片不提交 Git
- `uploads/`：运行时上传文件，按用户目录隔离，不提交 Git
- `outputs/`：运行时导出文件，按用户目录隔离，不提交 Git
- `OPENCLAW_API.md`：供 OpenClaw 机器人调用的内部 API 说明

## 数据库

默认数据库是 `data/products.sqlite3`。这个文件是业务数据，不进入 Git。产品目录 `data/catalog.xlsx`、材料明细 `data/stamping_materials.xlsx`、PDF 图纸目录 `data/drawings/`、物料图纸目录 `data/material_drawings/` 和上传产品图片目录 `data/product_images/` 也按运行数据处理，不进入 Git。每个产品可维护含税单价、产品状态和最多 5 张产品图片；图片按 `<BLD型号>_1.webp` 至 `<BLD型号>_5.webp` 保存。产品状态用于记录球头/衬套配置，例如“1 个球头 2 个衬套”。网页编辑接收最大 30 MB、5000 万像素的 JPG/PNG/WebP 源图片，保存时只保留长边不超过 1920 像素且不超过 500 KB 的 WebP 大图以及最大 320×240 的 WebP 缩略图。产品目录列表只加载缩略图，点击预览时才加载大图。NAS 上的 `data/` 目录要按 NAS 备份策略保护，更新代码时不要用本机数据覆盖 NAS 数据。

管理员菜单里的“业务数据同步”用于两端系统之间交换业务数据包。产品目录可显式携带图纸与产品实际引用的 WebP 大图；v4 数据包按 BLD 型号和图片位记录图片归属，不携带缩略图、归档或孤立图片。导入时先预览差异，再增量合并数据；选择导入图片后保留合规大图字节、生成本机缩略图、更新图片引用，并只清理已无任何引用的旧活动图片。导入不会覆盖本机账号、内部 API Key 或操作日志，媒体和数据库变更失败时会恢复。

数据库结构变化集中放在 `app/migrations.py`。新增字段或表时，添加一个新的 migration id 和对应函数。容器会先运行 `python -m scripts.init_database`，初始化成功后才启动 Gunicorn worker；迁移本身也使用跨进程安全的 SQLite 写事务。

产品目录 Excel 中的单元格图片可用 `tools/import_catalog_cell_images.py` 提取到 `data/product_images/`，脚本会解析 `DISPIMG` 图片映射，并应用 Excel/WPS 中的水平或垂直翻转。先运行 dry-run 查看匹配统计，确认后再加 `--apply` 写入图片和数据库：

```bash
tools/import_catalog_cell_images.py "产品目录/BLD catalogue 2603 new(2个OE).xlsx"
tools/import_catalog_cell_images.py "产品目录/BLD catalogue 2603 new(2个OE).xlsx" --apply
```

历史图片可使用同一幂等工具检查或批量转为 WebP；部署重建也会先自动执行一次：

```bash
python tools/migrate_product_images.py
python tools/migrate_product_images.py --apply
```

## 多用户文件和导入规则

上传和输出文件按用户隔离：

```text
uploads/u用户ID-用户名/
outputs/u用户ID-用户名/
```

生成文件名会带用户名，例如 `re260429-007-客户询价.xlsx` 或 `catalog-export-bld-007-260429.xlsx`。普通用户只能看到和下载自己的输出文件，管理员可以在最近结果里看到所有用户和旧根目录输出。

OpenClaw 内部 API 的询价导出固定写入 `outputs/openclaw/`，文件名统一为 `reYYMMDD_源文件名称.xls/xlsx`。号码数组/文字号码没有源文件，导出前必须由机器人询问并传 `source_name`；重名时自动追加 `_2`、`_3`。

会修改全局数据的导入操作使用导入锁，避免多人同时覆盖数据：

- 材料数据导入
- 单价确认导入
- 产品数据包导入

产品目录网页已停用 Excel 导入和模板下载。目录 Excel 导出与业务数据同步独立保留。

询价匹配和生产计划生成只处理当前用户的上传与输出，不使用全局导入锁。询价结果页生成的图纸压缩包保存在当前用户的 `outputs/u用户ID-用户名/` 下，原始 PDF 图纸保存在 `data/drawings/pdf/` 下，网页编辑上传的产品图片保存在 `data/product_images/` 下。

## 系统更新

右上角管理员菜单里的“系统更新”页面优先读取 `changes/*.json`，并继续读取 `项目交接说明.md` 的历史条目。新变更使用独立片段，避免多人或 AI 反复编辑同一篇长文档。

## 测试

```bash
uv run python scripts/verify.py
```

本机和 GitHub CI 共用统一验收入口。检查包括项目合同、依赖锁、Ruff、Python 编译、路由与 OpenAPI 快照。Pyright 覆盖 `app/`、`scripts/`、`tools/`、`app.py` 和 `wsgi.py`。完整验证运行 unittest 及客户资料、客户商品和产品开发模块的 pytest 用例。完整检查与 `--quick` 都要求通过[成本报价门禁](docs/operations/costing-category-acceptance.md)。验收环境需安装支持 `node --test` 和 TAP 报告的 Node.js，CI 使用 Node.js 22。单独复测使用 `uv run python scripts/verify.py --costing`。

统一验收会给每个子进程指定独立的临时数据、上传和输出目录，应用配置在隔离模式下跳过项目 `.env`。单独回归请在项目根目录用 `uv run python -m unittest tests.test_web_app_isolation` 这类包名，批量发现用 `uv run python -m unittest discover -s tests -t . -v`，以便在导入应用前启用测试保护。

### 生产 BOM 性能复测

在项目根目录执行以下命令。脚本在临时目录生成测试数据库，不需要本机业务数据，也不会连接 5055。

```bash
uv run python -m scripts.benchmark_material_bom --assemblies 600 --rounds 9
```

默认样本包含 600 个母件、1,200 个共享冲压件、20 种板料和 3,600 条装配关系。每个视图预热一次，记录从读取物料到准备首屏数据的耗时中位数，材料明细还包含可见行的删除校验值。摘要覆盖首屏内容、记录总数、筛选选项和相关校验值。比较不同版本时应使用相同样本，在同一机器上先比对摘要再比较耗时。计时不含模板渲染、浏览器和网络。
