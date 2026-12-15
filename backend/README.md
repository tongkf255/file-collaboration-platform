> 2026-10-13 19:35更新：M1已正式发布，数据库0002_spaces；旧0001状态段落为历史记录。最新证据见根目录M1验收与接续-2026-10-13.md。

# 文件平台后端

实施路线：按项目实现文档自研 FastAPI 后端，配套 Vben / Vue 前端。

## 当前范围

- Python 3.12 工程与依赖；实际测试版本见 requirements.lock.txt。
- 从环境变量读取普通配置，从挂载文件读取 MySQL、Redis、OBS 密钥；缺少必需配置时启动失败。
- SQLAlchemy MySQL 连接池，连接使用 UTC，密码通过 URL 对象传入。
- `/livez` 检查应用进程；`/readyz` 实际执行 MySQL SELECT 1 和 Redis PING，失败返回 503，不输出连接错误或凭据。
- OBS 此阶段仅校验配置和密钥可读性。健康接口不代表 OBS 对象访问成功，OBS 功能联调单独进行。
- Alembic 已包含第一版身份与作用域授权迁移。API 不会在启动时自动创建或修改表。
- 已实现登录、退出、当前用户与 CSRF 引导接口；使用 Argon2id、服务端会话、Secure/HttpOnly Cookie 和 Redis 登录限速。详见 authentication.md。
- 2026-10-13 现场复核：业务库已迁移至 0001_identity，正式管理员已由用户创建，认证 API 和 Vben 账号界面均已部署于集群内部，本机私有 HTTPS 入口验收通过。文件和团队管理业务接口尚未实现；修复结果、验证范围与下一步见根目录《修复验收与项目进度-2026-10-13.md》。

## 安装与测试（PowerShell）

在 backend 目录、Python 3.12 环境执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
.\.venv\Scripts\python.exe -m pytest -q
```

实际启动前按 `.env.example` 将变量设置到进程环境，并提供相应密钥文件；示例文件不会被自动加载。不要将真实密钥提交到代码仓库。

```powershell
.\.venv\Scripts\python.exe -m uvicorn file_platform.main:create_app --factory --host 127.0.0.1 --port 8000
```

首次应用部署会将 Kubernetes 中已有的 mysql-auth、redis-auth、obs-auth 挂载为文件；obs-config 提供区域、桶名和端点。当前 API 无需 Kubernetes 管理权限。

## 迁移约束

Alembic 仅需 MYSQL_* 配置，不依赖 OBS 密钥。迁移命令从本目录运行。

```powershell
.\.venv\Scripts\python.exe -m alembic history
```

第一版结构与验收边界见 identity-schema.md。0001_identity 已完成正式迁移，不要重复初始化或重建数据。后续结构变更仍先在独立 MySQL 测试库验证，再通过受控迁移任务发布。

MySQL 的部分 DDL 会隐式提交，不能把迁移失败理解为已自动完整回滚。后续迁移须有备份、维护互斥和失败恢复步骤。

## M1（0002_spaces）后端边界

用户/团队/成员/空间/审计接口位于 `src/file_platform/m1.py`。创建账号强制首次改密，改密撤销全部会话；所有写入与成功审计同事务提交，提交失败不返回成功。平台管理权不隐含团队或个人空间读取权。

当前个人演示规模下，M1 请求先锁定平台范围行，再校验会话/最新权限；成员修改额外锁定团队空间并增加 revision。此顺序使停用账号与最后负责人变更串行，避免交叉锁定用户死锁。此锁也覆盖 M1 读取，长事务会阻塞其他 M1 请求；不代表多租户高并发方案。上线前必须在隔离 MySQL 执行并发测试，SQLite 不验证行锁。

数据库从 0001 原地升级到 0002，补个人/团队空间，保留账号 ID、密码哈希及角色绑定。`bootstrap-admin` 仍仅适用于空库，现有生产管理员不得重新初始化。部署生成器当前输出 `file-platform-migrate-0003`；先确认正式备份与恢复工具支持目标 schema，再执行一次迁移和发布。MySQL DDL 不能整体回滚，不能以降级迁移替代数据恢复计划。

## 离线接口文档

`openapi.json` 是认证和 M1 API 的 OpenAPI 3.1 契约。生产 `/docs`、`/redoc`、`/openapi.json` 保持关闭；该文件不含真实账号或凭据。通过本地 OpenAPI 查看工具导入即可查看请求、响应、Cookie 和 CSRF 约束。

在项目根目录运行 `backend/.venv/Scripts/python.exe backend/tools/export_openapi.py` 重新生成；追加 `--check` 检查已保存文件是否一致。导出读取 FastAPI 路由和实际 Pydantic 请求模型，不启动应用生命周期、不连接数据库。自定义校验器的长度/用户名约束、响应形状和权限说明由脚本补充；改接口时应同步更新并重新生成。

## M1 管理改进（0003_directory_admin）

仅平台管理员可创建和删除团队。创建时显式指定一个已启用用户为负责人，只给负责人建立成员关系，创建人没有默认成员身份。用户列表支持 search 和 active_only，用于负责人候选搜索。

DELETE /api/v1/users/{id} 和 DELETE /api/v1/teams/{id} 实施业务删除：从列表隐藏、立即撤销会话或团队访问、不能通过启用接口恢复；保留带 deleted_at 的关联记录和不可复用用户名，以维护历史审计。不能删除当前登录账号；唯一有效负责人须先移交或删除对应团队。所有删除及成功审计同事务。该语义不代表物理擦除个人信息；M2 文件清理需另行实现。

审计响应新增 actor_username，界面直接显示账号，actor_id 与 request_id 折叠查看。用户名目前不可更名且删除后保留，因此历史关联仍可解析。迁移只给 users/teams 增加可空字段；不能通过生产降级恢复被删除的账号或团队。
