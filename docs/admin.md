# 维护后台

入口为 `/admin/`，公开区划查询页的页脚提供链接。后台默认关闭，没有内置账号或默认密码。
本轮新增独立的 `divisions_admin` schema，保存账号、会话摘要、登录限流、修订、任务请求和审计；不修改现有 `divisions` 区划表结构。

## 1. 初始化与启用

先准备只供服务端读取的维护连接配置，例如从已验证的项目导入配置复制：

```bash
umask 077
cp /安全位置/import.ini config/maintenance.ini
chmod 600 config/maintenance.ini
```

该文件使用与 `config/backend.ini` 相同的 `[server]` / `[postgres]` 格式，连接项目维护账号。
两份配置的 PostgreSQL `host`、`port`、`dbname` 必须一致；可以使用不同的数据库账号。公开查询连接建议使用只读账号，维护连接使用项目导入账号。
维护配置不放在 `web/public/` 中，不纳入 Git；不要把密码放进命令参数或文档。

使用具有创建 schema 权限的迁移账号执行：

```bash
.venv/bin/python -m backend.manage --config config/maintenance.ini admin migrate
.venv/bin/python -m backend.manage --config config/maintenance.ini admin create-user --username admin --display-name 系统管理员
```

创建账号时终端会两次无回显询问密码，要求 12～128 个字符。首个账号必须为系统管理员。
自动化场景可显式使用 `--password-stdin` 从安全输入源读取，程序不输出密码。非交互终端不自动退回到回显输入。
迁移和账号初始化仅在显式执行这些命令时写入，服务启动、公开查询和后台登录页都不会自动迁移或创建账号。

如果迁移账号与运行维护账号不同，数据库管理员按实际角色名调整并执行 [维护授权脚本](../database/admin_permissions.sql)。
脚本仅授予本项目所需的 schema、表和序列权限；全量数据导入仍需原导入账号具备的表所有权和建表权限，不要求使用 PostgreSQL 超级用户。

把 [配置示例](../config/admin.example.ini) 中的 `[admin]` 节合并到实际 `config/backend.ini`：

```ini
[admin]
enabled = true
maintenance_config = config/maintenance.ini
public_origin = http://127.0.0.1:3100
secure_cookie = false
session_minutes = 120
trusted_proxies =
```

- `public_origin` 必须与浏览器实际访问的协议、主机和端口完全一致；按实际端口替换 3100。`localhost` 与 `127.0.0.1` 是不同来源。
- 本机 HTTP 调试可以设 `secure_cookie=false`；非本机访问必须使用 HTTPS，并设 `secure_cookie=true`。公网 HTTP 入口应重定向到 HTTPS，后端保持在受控的代理后方。
- 开发服务器使用 3101 时，调试用配置的 `public_origin` 应设为浏览器访问的 3101 来源；生产配置则使用实际对外来源。
- 反向代理场景如需按真实客户端地址限流，`trusted_proxies` 只填写实际代理 IP / CIDR，例如 `127.0.0.1/32`。为空时不信任 X-Forwarded-For；不允许配置全地址网段。服务从代理链右侧识别第一个非可信来源，不能仅凭客户端提供的头推断地址。
- 维护连接配置和本节修改后重启服务生效。真实配置仅由部署人员维护，不通过网页读取或更改。

```bash
.venv/bin/python -m backend.manage doctor
.venv/bin/python -m backend.manage service restart
```

然后访问 `/admin/` 登录。未启用或未完成初始化时，登录页会提示联系部署管理员；公开查询保持可用。

## 2. 角色权限

| 角色 | 查看版本 / 任务 / 修订 | 创建修订 | 审核修订 | 执行维护 / 切换版本 / 日志 | 账号管理 / 审计 |
| --- | --- | --- | --- | --- | --- |
| viewer · 只读查看 | 是 | 否 | 否 | 否 | 否 |
| editor · 修订编辑 | 是 | 是 | 否 | 否 | 否 |
| operator · 维护操作 | 是 | 否 | 是 | 是 | 否 |
| admin · 系统管理员 | 是 | 是 | 是 | 是 | 是 |

角色定义在 `backend/admin_security.py`，账号角色保存在数据库。页面显示与后端权限检查使用相同的服务端角色定义。
浏览器返回的角色或权限不能作为写入授权；每次请求重新读取会话对应账号，任务开始前再次核对请求人的权限。
账号停用、角色变更、密码重置和个人密码修改会撤销相应会话；不能通过网页移除最后一个启用的系统管理员。
审核者不能审核自己创建的修订，管理员也不例外。小团队可创建独立编辑和审核账号。

## 3. 页面功能

- **维护总览**：当前版本、展示记录数、版本数量、待审核修订和维护任务数量。
- **数据版本**：查看已导入版本，校验目标记录数量及元数据报告后切换当前指针。请求包含页面所见当前版本，出现并发变更时返回冲突，不覆盖其他人的操作。既有浏览页面继续固定原版本。
- **维护任务**：触发固定的刷新、导入和区划备份动作，查看阶段、结果与可见日志。列表每 5 秒刷新，同步当前版本信息。网页不能指定任意命令、SQL 内容或服务器文件路径。
- **人工修订**：针对既有村级记录提交更名或同省父乡级调整，提供公开依据、原因和生效日期，再由其他人员审核。审核本身不会直接修改当前区划数据。
- **操作审计**：系统管理员分页查看登录成败、账号变更、任务、版本和修订操作。业务修改与成功审计同事务提交；不记录密码、密码摘要或原始会话值。
- **账号权限**：创建账号、调整角色 / 启用状态、重置密码。所有登录账号都可修改自己的密码。

状态变更通过页面对话框确认，失败提示保留在对话框中；关闭再打开会清空提示和表单。密码不会保存到本地存储。

## 4. 维护请求与修订发布

后台任务请求持久化到 `task_requests`，前端为一次确认操作生成请求标识。重复提交同一请求不会再次启动任务。
独立 worker 在请求提交后启动，重新核对发起人权限，并复用命令行维护的文件锁、数据库 advisory lock、阶段记录和失败处理。
后台服务重启不主动取消已经启动的 worker。任务进程最长由当前实例 watcher 等待 2 小时；进程中断会记录结果或在后续核对时识别。
同一数据库有未完成的后台请求时，新请求被拒绝；与命令行维护冲突时记录跳过，不并发发布。
维护任务仍使用部署环境的原始数据、基线和既有 SQL 文件；缺少导入文件时直接提示尚未准备数据。

审核通过的数据库修订在下一次后台刷新任务持有维护锁时导出为既有 `data/patches/*.json` 格式，再由现有构建和校验管线应用。
已有本地同名修订不一致时拒绝覆盖。CLI 与后台共用 `scripts/patch_rules.py` 的校验，公开依据不得含凭据或签名参数。
页面会区分“审核通过”与“当前版本已应用”。新建的数据库修订应通过后台发起刷新发布；单独运行文件刷新命令不会自动同步尚未导出的数据库修订。
现有 CLI 文件台账仍兼容；数据库后台不自动接管历史 CLI 草稿，当前数据版本中的已发布台账仍可在查询页查看。

## 5. 登录与接口约束

- 密码采用随机盐的 PBKDF2-HMAC-SHA256，600,000 次迭代；只保存摘要。
- 原始会话只保存在浏览器 HttpOnly Cookie，数据库保存 SHA-256 摘要，按配置的绝对期限失效。
- HTTPS 使用 `__Host-` Cookie、Secure、HttpOnly 和 SameSite=Strict；本机 HTTP 使用限定在 `/api/admin` 的调试 Cookie。
- 写入要求固定来源校验、JSON 请求正文、登录、服务端权限和会话绑定的 CSRF 令牌。登录也校验来源，安全方法不执行业务修改。
- 请求正文最多 16 KiB，拒绝重复 JSON 字段。登录按连接地址与用户名双重限流，15 分钟窗口最多 10 次尝试；成功登录重置对应计数，过期桶会清理。
- 会话值、CSRF 值及密码不进入 URL、审计或普通访问日志。网页与接口禁止被框架嵌入，维护页不缓存、不参与索引。

安全设计参考 [OWASP 密码存储](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html)、[会话管理](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html) 和 [CSRF 防护](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html)。

| 方法 / 接口 | 权限或用途 |
| --- | --- |
| POST `/api/admin/login` | 同源登录，返回会话 Cookie 和 CSRF 校验值 |
| GET `/api/admin/session` | 当前账号和服务端权限 |
| POST `/api/admin/logout` | 撤销当前会话 |
| POST `/api/admin/account/password` | 校验当前密码后修改个人密码 |
| GET `/api/admin/overview` | versions.read |
| GET `/api/admin/versions` | versions.read |
| POST `/api/admin/versions/activate` | versions.activate |
| GET / POST `/api/admin/patches` | patches.read / patches.create |
| POST `/api/admin/patches/{id}/review` | patches.review，且非创建人 |
| GET / POST `/api/admin/tasks` | tasks.read / tasks.run |
| GET `/api/admin/tasks/{id}/logs` | tasks.logs，只返回匹配目标库的脱敏记录 |
| GET / POST `/api/admin/users` | users.manage |
| POST `/api/admin/users/{id}` | users.manage |
| POST `/api/admin/users/{id}/password` | users.manage |
| GET `/api/admin/audit` | audit.read |

分页接口接受 `page` / `pageSize`。所有 POST 需要 `Origin`，登录外的 POST 还需要 `X-CSRF-Token`；外部自动化必须同样遵循权限与校验，不使用网页初始化接口创建首个账号。

## 6. 备份和恢复范围

后台的“备份区划数据”继续使用第一轮项目格式，只包含 `divisions` 的区划数据表，**不包含 `divisions_admin` 的账号、会话和审计**。
部署人员需要为维护 schema 配置独立的数据库备份策略；恢复维护 schema 后应撤销恢复出来的会话，核对未完成任务，再开放维护入口。
区划备份保留规则按目标数据库标识分组；其他数据库及没有分组标识的历史备份不会被新任务自动删除。
该版本不自动删除审计记录，不提供在线账号物理删除或未经校验的版本覆盖。

## 7. 验证

集成测试只使用显式配置且以 `_test` 结尾的隔离数据库，验证会话、权限拒绝、CSRF、限流、最后管理员保护、修订审核、版本切换与审计回滚、任务幂等与 worker 权限复核。
测试会清理专用测试库中的维护表，不得指向实际环境。公开 API 的回归测试继续执行。

```bash
DIVISIONS_TEST_CONFIG=/绝对路径/test.ini .venv/bin/python -B -m unittest discover -s tests -v
(cd web && npm run check)
```
