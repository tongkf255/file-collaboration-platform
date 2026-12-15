# 登录接口：实现与操作说明

2026-10-13 现场复核：认证 API 已在集群内部部署，业务库已执行 0001_identity，正式管理员已由用户交互创建；Vben 账号页面和本机私有 HTTPS 访问已验收。没有公开注册入口，也没有默认密码。修复结果和最新测试见根目录《修复验收与项目进度-2026-10-13.md》。

## 为什么需要这一步

用户表只能保存账号。应用还需要校验密码、生成登录凭证、识别后续请求，以及在退出或停用账号后拒绝旧凭证。文件和运维接口之后都要接入同一套会话校验，再检查具体资源权限。

## 完整请求流程

所有路径以 `/api/v1/auth` 开头，前端和 API 配置为同一 HTTPS 站点。当前允许来源为 `https://localhost:18443`，经本机 SSH 通道访问。浏览器请求保留 Cookie。

1. `GET /csrf`：返回 `csrf_token`。未登录时设置十分钟的临时 HttpOnly Cookie；已有会话 Cookie 时返回与该会话绑定的校验值。此接口不证明用户已经登录，也不延长会话。
2. `POST /login`：JSON 内容为 username、password。必须带准确的 `Origin` 和上一请求返回的 `X-CSRF-Token`。成功返回用户 id、username、display_name 和新 csrf_token，同时设置新的会话 Cookie，并删除临时 Cookie。同一浏览器旧会话会被撤销。
3. `GET /me`：根据会话 Cookie 查询当前用户，并更新最近活动时间；没有有效会话时返回 401。响应不包含密码、密码哈希或会话令牌。
4. `POST /logout`：带准确 Origin 和当前会话的 X-CSRF-Token。服务端撤销会话并清理 Cookie，返回 204；同一凭证重复退出也可返回 204。旧凭证不能继续访问 /me。

刷新页面后可以重新 GET /csrf 获取校验值，无需将认证令牌保存到 localStorage。

## 密码、Cookie 与 CSRF 分别保护什么

- Argon2id 是密码哈希算法，不是可逆加密。库负责随机盐，固定参数为 64 MiB 内存、3 次迭代、4 路并行；每个 API 进程最多同时执行两个密码哈希操作。新密码要求 12～128 个字符，不截断密码。旧参数的有效密码在登录后自动重新哈希。正式部署前还要结合 API 副本数和资源限制测量容量。
- 会话令牌使用 32 字节安全随机数，数据库只保存 SHA-256 摘要。随机令牌的摘要与密码的 Argon2id 哈希用途不同，不能用快速摘要替代密码哈希。
- `__Host-fp-session` Cookie 使用 Secure、HttpOnly、SameSite=Strict、Path=/，不设置 Domain。Secure 限制 HTTPS；HttpOnly 禁止页面 JavaScript 读取令牌；SameSite 限制跨站携带 Cookie；__Host 前缀要求浏览器使用主机范围 Cookie。
- CSRF 校验值通过 HMAC 与 HttpOnly Cookie 内的随机令牌绑定，响应 JSON 不暴露原令牌。写请求同时校验精确 Origin 和自定义请求头；跨站请求被拒绝。登录前也执行该检查，防止登录 CSRF。
- 当前不开放跨域 CORS。页面与 API 要经同一个站点转发。不能为方便联调放开任意 Origin，也不能关闭 Cookie 的 Secure 属性后直接公开 HTTP。

算法用法参考 [argon2-cffi 官方接口说明](https://argon2-cffi.readthedocs.io/en/stable/api.html)；来源与自定义请求头防护参考 [OWASP CSRF 指南](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html)。

## 会话与限速配置

| 配置 | 默认值 | 含义 |
| --- | --- | --- |
| AUTH_PUBLIC_ORIGIN | 环境配置必填 | 实际 HTTPS 站点来源，例如 https://files.example.com，不带尾斜杠、路径或账号密码 |
| AUTH_ABSOLUTE_SECONDS | 28800 | 登录后最多 8 小时，即使持续操作也会到期 |
| AUTH_IDLE_SECONDS | 1800 | 连续 30 分钟没有有效活动就过期 |
| AUTH_RATE_WINDOW_SECONDS | 300 | 登录尝试计数窗口 5 分钟 |
| AUTH_ACCOUNT_ATTEMPTS | 10 | 每个规范化账号每窗口最多尝试 10 次 |
| AUTH_SOURCE_ATTEMPTS | 50 | 每个来源地址每窗口最多尝试 50 次 |

登录尝试包括成功和失败，不因登录成功清零。Redis Lua 脚本原子检查并更新两类计数；超限返回 429 和 Retry-After，Redis 不可用时返回 503，不绕过限制。来源取 ASGI 连接地址，应用不自行信任 X-Forwarded-For。当前 API 禁用代理头信任，入口覆盖转发头，私有网页与代理链路已验收；来源维度由单代理后的用户共享。未来多用户入口需明确可信代理边界，不直接信任任意客户端转发头。

每次受保护请求重新检查用户状态、会话撤销、auth_version、绝对到期和空闲到期。会话校验与活动更新时间在同一事务中持锁完成；不延长绝对有效期。未来密码重置与停用接口必须正确修改授权版本或撤销会话。已有长连接、进行中的请求不宣称即时中断。

## 验证证据与边界

- Windows 本地：50 项通过，34 项需要真实 MySQL/Redis 的测试按设计跳过；pip check 通过。
- 2026-10-13 Linux 隔离 MySQL 8.4.11、Redis 8.2.10：84 项全部通过，包含身份约束和维护工具测试。HTTP 测试使用 FastAPI TestClient；真实网页 HTTPS 与前端浏览器测试另行验证，不能混为同一套测试。
- 覆盖 Cookie 属性、登录与退出、旧令牌重放、会话轮换、通用登录错误、账号停用、授权版本变化、会话到期、活动时间更新、CSRF、输入限制、故障拒绝、并发 Redis 限速及窗口到期恢复。
- 验证密码检查期间停用账号不能创建会话；对成功密码校验后的账号状态、密码摘要和授权版本执行持锁复查。
- 测试使用独立命名空间、临时数据库卷与专用测试密码；Redis 只监听容器回环地址，通过控制节点本地端口转发访问。结束后删除整个临时命名空间。
- 模型与数据库结构比较通过，本阶段不新增迁移。测试客户端仍有一条已知弃用提示。
- 认证日志只记录结果、请求标识和必要的用户 ID，不记录密码、Cookie、CSRF 值。尚无持久化审计表或审计查询界面，不将这些日志视为完整审计功能。
- 交互管理员初始化已完成正式使用，Vben 登录、工作空间与账号页面已部署。尚未实现：用户管理、改密/重置密码、首次登录强制改密、敏感操作近期认证、MFA，以及过期会话定时清理。2026-10-13 前端已修复跨标签页并发恢复，并在退出 403 后仅通过 `/me` 确认 401 才清理本地状态，后端 CSRF 防护未放宽；本机 HTTPS 验收通过。

## 当前操作边界

用户已完成首次迁移、管理员初始化和 API 部署，不应在普通重启后重跑这些初始化步骤。历史操作说明见 deploy/README.md。后续迁移继续使用受控 Job，不直接运行无互斥保护的 Alembic 命令，也不向用户表插入明文密码。当前账号备份与审查问题已处理；下一步推进团队、个人空间和成员权限业务。
