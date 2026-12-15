# 成本核算独立试用

用户已确认进入 Docker 本机正式接入阶段，日常入口与权限见 [正式成本核算](costing.md)。本文保留独立验收环境的运行方法与记录。

本阶段验证查看、查询、修改、新建和复制成本。核算逻辑属于项目内 `app/modules/costing`，独立试用不依赖正式产品目录、供应商档案或 BOM。正式 5055 页面及 NAS 不随试用更新。

## 启动与停止

在项目根目录运行：

```bash
uv run python tools/costing_trial.py start
uv run python tools/costing_trial.py status
uv run python tools/costing_trial.py stop
```

默认地址为 `http://127.0.0.1:5056/`，仅本机访问。启动工具拒绝端口 5055，检测重复进程及端口占用；停止时核对进程身份，不影响正式服务。

试用服务并行处理请求，浏览器空闲预连接不会阻塞登录页；停止后允许复用旧连接留下的端口状态，但仍拒绝实际被其他监听服务占用的端口。

首次启动显式初始化独立库并显示一次随机登录口令。配置仅保存口令哈希，后续启动不会重置密码。可在初始化前通过 `BLD_COSTING_TRIAL_PASSWORD` 提供 12–256 字符口令；不要把口令写入仓库、命令历史或共享日志。已有环境遗失口令时应先保护数据并进行明确的凭证恢复，不能删除成本库重新开始。

已有访问配置但成本数据库缺失时，初始化和启动均会停止并提示恢复已有成本库，不会重建空库。

需要隔离验收数据或只读演示时：

```bash
uv run python tools/costing_trial.py start --data-dir /tmp/bld-cost-acceptance --port 5057
uv run python tools/costing_trial.py stop --data-dir /tmp/bld-cost-acceptance
uv run python tools/costing_trial.py start --data-dir /tmp/bld-cost-acceptance --port 5057 --read-only
```

默认持久数据目录为 `data/costing-trial/`。`costing.sqlite3` 保存核算单、修订和参考资料；`access.json` 保存会话密钥与访问配置；`server.log` 保存服务日志。该目录由 Git 忽略，Docker 构建已有的 `data/` 排除规则同样适用。

该入口是本机验收服务，不作为多用户正式部署入口。Web 工厂不创建数据库或更改密码；初始化在启动服务前执行。编辑通过登录、CSRF 与权限控制的应用接口进行，自动化不得直接修改运行数据库。

## 新账本验收

仅支持新格式独立库。已有旧库时保留原目录和备份，使用新的隔离目录验收。启动、初始化和直接服务都不会把旧单转换成新单。旧 Excel 试导、净重补录和编码整理已退役。

试用环境允许建立独立样单、维护手填金额、修改、复制和导出新版快照。正式资料的选件、取重、更新和同步须在隔离的完整项目中验收。禁止将合成数据导入生产。见[规范资料接入](costing.md)和[验收清单](costing-category-acceptance.md)。
