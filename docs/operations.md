# 部署与数据维护

所有命令在项目根目录执行，使用 `.venv/bin/python`，Windows 运行服务时使用 `.venv\Scripts\python.exe`。
配置仍使用 `config/backend.ini`；导入、恢复和刷新可通过 `--config` 指向另存的维护账号配置。

## 环境检查

```bash
.venv/bin/python -m backend.manage doctor
.venv/bin/python -m backend.manage --config /绝对路径/import.ini doctor --maintenance
```

检查 Python、依赖、配置、前端构建、数据库连接、pg_trgm、当前版本和监听端口；维护模式额外检查工具与基本写入权限。
结果仅包含检查项及说明，不输出数据库连接参数。检查不会安装依赖、修改配置或写入业务数据。
新库还没有导入数据时，`dataset` 检查失败是预期结果。端口上已有健康的本项目服务时可以通过检查。

## 本地后台服务

```bash
.venv/bin/python -m backend.manage service start
.venv/bin/python -m backend.manage service status
.venv/bin/python -m backend.manage service restart
.venv/bin/python -m backend.manage service stop
```

启动会等待数据库健康检查通过后返回；重复启动同一个托管实例不会创建第二个进程。
状态和日志位于 `data/runtime/service-*.json` / `service-*.log`，文件名按配置文件路径区分。
停止前验证 `/api/live` 的随机实例标识，不会停止由其他方式启动的服务或其他项目的进程。
如果显示 `external`，说明端口由手动启动或系统托管的服务占用，应使用原来的管理方式。

- `/api/live`：进程存活检查，不访问数据库。
- `/api/health`：数据库和当前数据版本就绪检查。

本地后台模式不负责开机自启或异常重启。服务器上使用 systemd 等系统服务管理器。

## 服务器部署

`deploy/` 提供以下示例，均需替换路径、运行用户、域名和端口后由部署人员安装：

- `postgresql.service.example`：查询服务的 systemd 单元。
- `postgresql.nginx.conf.example`：将页面和 API 同源代理到后端。
- `postgresql-refresh.service.example` 与 `postgresql-refresh.timer.example`：每月 15 日 03:00 刷新数据，采用服务器时区。

示例约定服务名为 `china-divisions.service`、维护服务名为 `china-divisions-refresh.service`，可按实际情况调整。
查询服务使用只读账号，维护服务使用独立导入账号；配置文件应仅允许相应运行用户读取。
服务工作目录必须是项目根目录，ExecStart 使用项目虚拟环境中的 Python；前端需先完成 `npm ci` 和 `npm run build`。
反向代理入口配置实际 HTTPS 证书。安装示例文件前先检查目标机器已有同名服务和配置，避免覆盖其他站点。
这些文件只是模板，项目命令不会自动执行 sudo 或修改本机系统服务。

## 更新与任务记录

```bash
.venv/bin/python -m backend.manage --config /绝对路径/import.ini refresh
.venv/bin/python -m backend.manage --config /绝对路径/import.ini refresh --skip-fetch
.venv/bin/python -m backend.manage task-status
.venv/bin/python -m backend.manage task-status --id 任务ID
```

维护任务统一记录 ID、类型、阶段、状态、起止时间、耗时和最后成功时间。API 按目标数据库区分任务，查询账号与导入账号共享目标标识，临时恢复库的任务不会覆盖业务库状态。刷新依次经过抓取、构建、校验、SQL 生成及数据库导入。
SQL COPY 每处理一万条更新进度；后续写入、索引与外键检查阶段显示为校验。
`/api/status` 在原有版本信息上合并公开任务状态，页面的更新状态面板可显示当前阶段；原有页面轮询间隔为 60 秒。
对外状态只开放任务标识、类型、阶段、状态和时间，不暴露维护日志、错误详情、配置路径或连接凭据。

本机维护命令共用 `data/runtime/maintenance.lock`，数据加工与修订共用 `data/.refresh.lock`，锁覆盖数据库发布结束。
不同主机上的维护命令通过 PostgreSQL session advisory lock 防重入；SQL 导入和恢复另外使用事务 advisory lock。
已有任务时命令返回退出码 3，不重复执行；普通失败返回 1，取消返回 130。
接口未就绪而跳过抓取时记录 `skipped`，不把残留文件再次发布到数据库。进程异常退出后，状态读取会识别失去维护锁的未完成任务。
原始维护输出记录在 `data/runtime/jobs/任务ID.log`，已知配置密码会被脱敏；任务元数据位于同目录的 JSON 文件。
本轮不自动清理任务历史或数据库版本，按实际存储策略管理这些记录。

## 定时更新

在 macOS / Linux 的当前用户下管理本项目 cron：

```bash
.venv/bin/python -m backend.manage --config /绝对路径/import.ini schedule install --dry-run
.venv/bin/python -m backend.manage --config /绝对路径/import.ini schedule install
.venv/bin/python -m backend.manage schedule status
.venv/bin/python -m backend.manage schedule remove
```

默认每月 15 日 03:00，使用机器的系统时区；可加 `--schedule '0 3 15 * *'` 指定时间。
安装只替换本项目的 crontab 标记块，保留其他任务，并记录项目目录、Python、工具路径和配置文件路径。
预览不修改 crontab；移除仅移除本项目标记块。定时输出位于 `data/runtime/scheduled.log`。
同一项目选择 cron 或 systemd timer 其中一种；机器休眠期间 cron 不补跑，systemd timer 示例启用了 Persistent。

## 数据备份

```bash
.venv/bin/python -m backend.manage --config /绝对路径/import.ini backup
.venv/bin/python -m backend.manage --config /绝对路径/import.ini backup --keep 5
.venv/bin/python -m backend.manage --config /绝对路径/import.ini backup --output /备份目录/manual.zip
```

备份使用 PostgreSQL REPEATABLE READ 只读事务，对本项目四张表创建同一时刻的逻辑快照；包含所有已导入版本。
这是项目专用的 ZIP 格式，包含四个 COPY CSV 数据文件和 manifest.json，不是 pg_dump 的自定义格式，不使用 pg_restore 导入。
清单记录创建时间、PostgreSQL 版本、目标数据库分组标识、当前数据版本、各表行数及 SHA-256。无需额外安装 PostgreSQL 客户端工具。
全量备份和恢复采用独立批处理连接，不沿用交互查询的 30 秒超时。
默认写入 `data/backups/divisions-时间-随机ID.zip`，只在新备份成功后保留最近 3 份有效的自动命名备份。
保留规则按目标数据库分组；其他数据库和没有分组标识的历史备份不自动删除。自定义名称和不属于本项目格式的文件不会被自动清理，已有同名文件不会被覆盖。
备份、任务记录及实际配置均被 Git 忽略。备份应另存到独立存储，不能把本机同盘副本当作唯一备份。

## 恢复到独立空数据库

先创建空的目标数据库，并把目标连接信息写入单独的 INI。随后执行：

```bash
.venv/bin/python -m backend.manage --config /绝对路径/restore.ini restore --file /备份目录/divisions-备份文件.zip
```

恢复前校验文件清单和所有文件摘要，随后在事务中创建项目表、写入数据、核对行数、当前版本及外键。
目标 `divisions` schema 中任一项目表已有数据时会拒绝恢复，不删除、不覆盖现有记录，也不触及其他 schema。
恢复使用当前仓库维护的表结构，不执行备份包内的任意 SQL。校验或导入失败时回滚本次事务。
完成后先用目标配置执行 `doctor` 和查询验证，再安排实际服务切换。工具不自动修改运行中的服务配置。

## SQL 与数据版本交付

```bash
.venv/bin/python -m backend.manage export-sql
```

导出命令在 SQL 旁生成 `.manifest.json`，记录数据版本、记录总数、SQL / 表结构 SHA-256、代码提交号及工作区是否有未提交改动；无 Git 历史的分发包中，代码提交号可为空。
通过管理命令导入时，如果存在这份清单，会先核对摘要；没有清单的已有 SQL 文件仍可导入。
发布源码与数据时应同时附带 SQL、清单和对应代码提交号；全量 SQL 及备份均不纳入 Git。

## 集成测试

GitHub Actions 使用独立 PostgreSQL 服务和本地生成的小规模五级数据，不下载全国数据、不连接实际业务数据库。
测试覆盖事务导入、同码容器、历史筛选、任务防重入、备份摘要、空库恢复、已有数据保护、备份保留规则和托管服务生命周期。
测试库名称必须以 `_test` 结尾；恢复测试会创建并删除独立的随机测试数据库，因此测试账号需要 CREATEDB 权限。

```bash
DIVISIONS_TEST_CONFIG=/绝对路径/test.ini .venv/bin/python -B -m unittest discover -s tests -v
```

测试不访问公网抓取接口、不安装实际 crontab、不操作原有服务或实际业务库。

维护后台通过独立账号、会话、权限与审计衔接这些命令，参见 [维护后台](admin.md)。区划 ZIP 备份不包含维护 schema，维护账号和审计需另行备份。
