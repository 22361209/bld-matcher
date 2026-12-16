# BLD Page Protocol

UI protocol version: 1.5.

## Page Shell

所有完整页面最终继承 `templates/base.html`。基础模板负责语言、meta、资源版本、导航、消息区、页面宽度、全局对话框和脚本入口。业务模板只填充页面插槽。

每张协议页面必须声明：

- `page_id`：稳定的 `domain.view` 标识，例如 `admin.system_updates`，供测试和 JavaScript 定位。
- `page_type`：只能是 `workbench`、`list`、`edit`、`import-preview`、`background-job`、`system-admin` 之一。

标准插槽：

- `page_title`：浏览器标题。
- `page_header`：标题、说明和主要状态。
- `page_toolbar`：主要命令和视图切换。
- `page_filters`：可进入 URL 的筛选条件。
- `page_content`：表格、表单或工作台主体。
- `page_modals`：使用共享 Dialog 组件。
- `page_scripts`：只引用页面 ES Module，不写内联代码。

## Page Types

1. `workbench`：上传或录入、执行、进度、结果和历史。
2. `list`：标题、指标、筛选、表格、分页和行操作。
3. `edit`：对象身份、字段分组、校验、保存/取消和危险区。
4. `import-preview`：上传、解析摘要、差异、确认选项、应用结果。
5. `background-job`：状态、进度、取消、重试、结果和错误详情。
6. `system-admin`：配置、权限、审计和不可逆影响说明。

新页面必须声明所属类型。不能用“新建一套布局”回避协议。

## Shared Components

- `PageHeader`
- `Toolbar`
- `FilterBar`
- `MetricStrip`
- `DataTable`
- `Pagination`
- `FormField` / `FieldError` / `ErrorSummary`
- `FormActions`
- `StatusBadge`
- `EmptyState` / `ErrorState` / `LoadingState`
- `ConfirmDialog`
- `JobProgress`

组件使用语义名称；禁止继续把 `materials-*`、`inquiry-*` 等业务类名当作跨页面组件。

## Precision Workbench Visual System

1.5 版以生产 BOM 的新增母件为视觉基准。导航用石墨蓝底和蓝色下划线标识所在模块，登录与导航共用 `static/bld-wordmark.svg`，浅底登录页通过 `#ink` 使用深色字标。工作区用浅灰底、连续的白色表面和细分隔线。登录页在浅灰背景上固定展示一款控制臂，手机竖屏将产品图置于表单上方，较矮的窄屏收为横幅。

- 桌面端页面内容使用可伸缩全宽工作区；主数据表与表单保持紧凑密度，不使用大幅营销式标题或装饰卡片。询价首页和生产料单首页是稳定搜索入口，可保留居中的大标题、说明、关键统计与垂直留白。
- 除两个首页外，页面不设置独立的页首标题、说明或指标摘要；当前导航高亮和浏览器标题承担页面身份识别，页面内容从首个检索、操作、表单或内容区直接开始。
- 表格使用浅色表头、12px 列名和 13px 正文，面板、工具栏与数据表平铺。弹窗和浮层可用阴影。主操作及焦点使用 BLD 蓝，删除、警告、状态和合同可编辑字段保留各自的语义色。状态须有文字或图标辅助。
- `record-form`、`form-card` 和 `workbench-form` 的单值字段使用细底线。其他编辑区可将 `sheet-fields` 标在直接包含标签的容器上。表格内连续录入可使用 `sheet-cells`，聚焦时突出当前格。检索、文件、多行和复合选择控件保留完整边框。
- `static/components/precision.css` 在根节点定义全局颜色和 `--linear-*` 映射，覆盖主内容外的弹窗。共用字段规则在 `static/components/workspace.css`，业务页面不得复制导航、按钮、输入、表格或弹窗皮肤。
- 顶部导航使用流内吸顶定位，页面滚动时始终可见，不根据滚动方向切换显示。共享脚本持续提供导航实际高度供分页定位避让，原生锚点和滚动定位通过根节点 `scroll-padding-top` 留出同等空间；页级吸顶控件的顶部间距须加上导航高度，表格内部吸顶控件保持原定位。尺寸变化或滚动后保持菜单与触发按钮对齐，导航层级低于模态对话框。见 ADR 0047。
- 窄屏的工作台菜单可纵向滚动，子项随所属入口滚动。允许表格框内滚动，禁止页面根节点出现非预期横向溢出；主要操作与当前用户入口仍须可达。位于横向滚动导航内的下拉菜单必须以相对触发按钮的视口定位呈现，不得被滚动容器裁切。

## Interaction Rules

- GET 只读。创建、修改、停用、删除、生成和导入应用使用 POST/PUT/PATCH/DELETE。
- 筛选、排序、分页、标签页和当前视图写入 query string。
- 提交失败保留用户输入，显示错误摘要和字段错误；不得只弹出原始异常字符串。
- 提交中禁用重复操作，但服务端仍必须有幂等或事务保护。
- 破坏性确认显示对象名称、影响和恢复方式。
- 长任务立即返回任务状态，不阻塞请求，也不伪造进度。
- 所有弹窗支持 Escape、焦点圈定、返回焦点和可访问名称。
- 主要操作在桌面与移动端均可见，长文本不得遮挡按钮或表格内容。

## Search, Action And Candidate Controls

搜索、操作按钮和候选下拉必须按控件职责组合，不能由页面临时调宽、调色来修正。

- 页面搜索与操作工具栏统一使用 13px 字号、700 字重、34px 控件高度、20px 行高和上下 6px / 左右 12px 内边距。菜单入口与原生下拉框遵循同一规格；共享 `static/components/command_controls.css` 负责这些尺寸，产品页不再保留独立规则。
- 工具栏沿用 `workspace-command`、`command-actions`、`data-section-actions`、`search-form` 等共享容器；特殊操作栏用无布局副作用的 `command-controls` 标记。规则仅匹配直接操作控件，弹层内部表单和表格行操作保持自己的规格。内嵌查询/上传按钮同为 34px，组合输入外框另含上下各 1px 边框；文本搜索框、复选框和手机输入尺寸不套用按钮规则。
- 可用搜索输入声明 `data-search-shortcut` 和 `aria-keyshortcuts="Shift+f"`，由共享 `search_shortcut.js` 处理 Shift+F：聚焦并选中已有文字，不自动提交。当前不在输入框、文本域、选择框或可编辑内容内编辑时触发，保留正常大写 F 输入；默认使用当前页面第一个可见可编辑搜索框。打开弹窗或列筛选面板时只在当前对话框内查找；隐藏、折叠、禁用、只读或无搜索框时不拦截按键。普通编辑字段、上传框和行内产品选择器不标记为页面搜索。Ctrl/⌘+F 继续使用浏览器查找；局部刷新后的新搜索框遵循同一协议。
- 普通 `search-form` 的单个文本输入在桌面端使用共享的 `--search-field-width: 320px`；窄屏时输入占满可用行宽。多条件筛选、表格列筛选和弹窗字段按其容器网格布局，不套用单字段命令行规则。
- “一个输入 + 立即执行的一个操作”（例如新增客户、增加产品候选值）使用 `search-form inline-search-command`。它在桌面端保持输入与按钮同一行、8px 间距和 16px 内容缩进；搜索清除按钮生成的 `.search-input-wrap` 也必须保持该宽度，不能把操作挤到下一行或远端。窄屏才允许换行，并使用 12px 横向缩进。
- 执行查询、保存、导入等主要提交使用 `linear-button primary`；打开新增、下载、取消、重置和返回等普通动作使用 `linear-button subtle`；删除、停用等高影响操作使用 `linear-button danger` 并遵循确认规则。动作条普通按钮与下拉入口使用同一默认底色、描边和悬停反馈；打开菜单不另换蓝色。按钮颜色定义在 `static/components/command_controls.css`。页签、筛选选中态、状态标签及表格图标保留各自语义。一个操作组只保留一个 primary，工具栏操作放入 `command-actions`，弹窗或编辑表单的提交与取消放入 `form-actions`，不要为对齐给按钮写页面级尺寸或颜色。
- 所有候选下拉（combobox、产品候选选择器、列筛选候选）必须显式设置 `--linear-surface` 背景和 `--linear-text` 主文字色，说明文字使用 `--linear-muted`，新增候选使用 `--linear-accent`，悬浮/键盘当前项使用 `--linear-subtle`。不得依赖浏览器按钮默认文字色、父元素继承色或只在悬浮时才获得可读对比度。

这些规则由共享样式和 `tests/test_admin_add_form_layout.py`、`tests/test_combobox_styles.py` 的回归检查共同约束。新增控件类型或需要偏离该规则时，先更新本协议和相应回归测试；本次协议演进记录在 ADR 0017。

## Dense List Layout

主数据和查询结果列表使用同一条纵向结构，避免搜索区、表头和表体各自补写间距或底色：

- 列表命令区和 `data-resizable-grid` 必须位于同一个 `data-section`；命令区使用 `workspace-command`，表格紧随其后。共享命令区负责 12px 过渡间距、边框和表面色，页面不得另写搜索区到表格的背景或间距。
- 使用列拖拽、列筛选或静态操作列的表格必须带 `data-grid-table`。可移动列（含允许移动的操作列）在表头使用 `data-grid-column-heading` 和 `data-grid-column-label`，固定操作列使用 `data-grid-static-column-label`。表头文字左对齐、垂直居中。
- 列筛选的触发按钮、浮层和候选项分别使用 `data-grid-filter-trigger`、`data-grid-filter-panel` 和 `data-grid-filter-option`。候选项继续遵循上节的可读色 token，不能从产品、报价或材料页面复制一套筛选皮肤。
- `static/components/data_grid_controls.css` 是上述视觉规则的唯一来源；`static/components/data_grid_controls.js` 提供列排序与筛选交互。页面只传入自身列键、URL 状态和业务筛选，不复制控件代码或使用业务域前缀命名共享类。

这些结构由 `tests/test_project_contract.py`、`tests/test_admin_add_form_layout.py` 和 `tests/test_combobox_styles.py` 一并守护。新增密集列表必须复用此结构；若需要改变其通用布局或交互，先更新协议、回归测试和 ADR 0018 的后继 ADR。

## CSS And JavaScript

- CSS 只有三种所有权：`static/styles.css` 保存 token、reset 和基础壳；`static/components/*.css` 保存由 `base.html` 全局加载的共享组件；`static/pages/*.css` 保存由业务模板显式加载的页面规则。
- 基础层和共享组件层的选择器必须按界面职责命名，禁止出现产品、询价、材料、合同、报价、发货、同步、登录等业务词。业务选择器只能进入页面层。
- 基础文件最多 1400 行，共享组件单文件最多 1000 行，页面单文件最多 600 行。`static/styles.css` 和当前聚集组件还受精确行数棘轮约束，只能缩小；接近上限时必须按独立职责拆文件。
- 新 CSS 不得放在 `static/` 其他位置，不得使用 `@import` 隐藏依赖。共享组件必须且只能由 `base.html` 加载；每个页面 CSS 至少由一个非基础模板认领。
- 禁止 ID 选择器。禁止新增 `!important`；仅保留检查器中登记的 `[hidden]` 与图片导航占位兼容声明。业务页面只能覆盖必要布局，不复制按钮、表单、表格和弹窗样式。
- 跨页面类名按职责命名，例如 `data-section`、`search-command`、`choice-card`；页面类名使用清晰业务前缀。`workspace-header` 已废弃并由检查器阻止恢复；`search-hero` 仅允许询价首页作为兼容类名使用，生产料单首页使用页面级 `material-landing`。不得新增其他 `search-hero`、`materials-*` 共享类、`inquiry-*` 搜索壳或 `product-modal` 等旧类名。
- JavaScript 使用 ES Module、事件委托和 `data-*` 钩子，不按可见文字查找元素。
- 模板禁止 `<script>`、`<style>`、`onclick`、`onchange`、`onsubmit`。
- 页面根节点使用 `data-page="domain.view"`，只初始化当前页面模块。

当前所有完整页面均已迁入 `base.html`，`policy/legacy_allowlist.json` 中独立页面、内联脚本/事件和内联样式基线均为零。`scripts/check_project_contract.py` 阻止重新出现例外，`tests/test_project_contract.py` 额外验证 page ID 全局唯一。

页面专用脚本放在 `static/pages/`，必须以 `body[data-page]` 作为初始化边界。公共交互放在 `static/app.js`；当前破坏性提交统一使用 `data-confirm`，不在模板写事件代码。

页面资产按模板归属：页面 CSS 通过 `page_head` 引入，页面 JavaScript 通过 `page_scripts` 引入。`static/styles.css`、`static/components/` 和 `static/app.js` 只保留跨页面共享协议；禁止为了复用加载顺序，把单页选择器、弹窗或业务流程重新放回全局文件。项目继续使用浏览器原生 CSS 与 ES Module，不引入仅用于资产拆分的构建流水线。

共享数据列表使用 `data-resizable-grid` 框体、`data-grid-scroll` 滚动区和 `_data_grid_footer.html` 底栏协议。表头固定在框内滚动区顶部，表体支持双向滚动并以浅色细竖线区分列；底栏展示当前记录范围、筛选总数、相邻页码以及指定页跳转。跳转必须保留当前 query string 筛选并由服务端校正越界页码；局部刷新分页后表格纵向滚动归零，视口定位到明细表顶部。`data-reset-list-for` 是统一的“重置列表”入口：恢复适用的列顺序和列宽、清除列头筛选并回到第一页，但不清除主搜索或独立状态筛选。桌面端列宽调节必须提供独立于排序、筛选和列拖拽的边缘命中区，支持鼠标、键盘、双击重置和按登录用户持久化，并在指针取消、捕获丢失或窗口失焦时完整清理拖动状态。

## Acceptance

每种页面类型至少维护一个桌面和移动端基准流程，验证正常、空、错误、无权限、提交中和长文本状态。CSS 变更还要验证页面无根级横向溢出、所属样式请求成功且浏览器控制台无错误。静态协议、服务端渲染回归和真实浏览器验收缺一不可；页面协议变化需要 ADR 或 UI 协议版本说明。
