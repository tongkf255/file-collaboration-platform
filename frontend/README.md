# 原版前端与浏览器验收工具

> 2026-10-12 用户已选择 Vben。当前使用的前端为 `../frontend-vben/apps/web-antd`，说明见 `../frontend-vben/FILE-PLATFORM.md`。本目录原界面仅保留作回退参考，不再发布；以下为历史实现说明。自拟品牌及 Logo 已从新版页面移除。

本阶段完成登录页、工作空间首页、我的账号、退出登录及手机布局。文件空间、团队协作和运维工作台明确标为待开放，没有虚构业务数据。名称暂用“同帆”。

## 设计与技术选择

- Vue 3 负责界面及交互，与原实现方案一致；Vite 负责开发和生产打包。当前只有两个登录后页面，使用简单 hash 导航，暂不增加路由和状态库。
- 米白背景、深绿主色、细边框和留白构成统一样式；使用本地 SVG 和 CSS 图形，没有外部字体或图片请求。
- 浏览器通过同源 `/api/v1/auth/` 调用后端。会话由后端 HttpOnly Cookie 保存，不把登录凭证放进 localStorage 或 sessionStorage。
- CSRF 是防止其他网站借用用户登录状态发起操作的校验；每次登录、退出前重新取得校验值。保留后端对来源和安全 Cookie 的要求。
- 页面恢复、重新切回页面时检查身份；退出后通知其他标签页。退出请求失败时保留状态并提示重试，避免假装服务端已经撤销会话。

官方资料：[Vue 工具链](https://vuejs.org/guide/scaling-up/tooling)、[Vite 开发服务器配置](https://vite.dev/config/server-options)。

## 安装与构建

在本目录执行，使用与当前 Vite 兼容的 Node.js；本次验证环境为 Node.js 24.19.0。

```powershell
npm ci
npm run build
```

产物在 `dist/`。生产环境仅发布该目录中的静态文件，测试脚本、测试账号、证书以及 node_modules 不进入网站。

## 浏览器验收

需要 `../backend/.venv` 已安装后端依赖、测试依赖及 cryptography，且本机安装 Microsoft Edge。本次使用 Edge 执行 Playwright 浏览器测试。

```powershell
npm run build
npm run test:e2e
```

测试会自动生成短期本地证书和随机测试密码，启动仅监听回环地址的 FastAPI 测试服务与 HTTPS 静态预览，完成后停止服务。不修改系统证书信任、不连接正式数据库、不需要正式管理员密码。`.local/` 中内容不得随生产包发布。

测试运行实际 FastAPI 认证逻辑和 Argon2 密码校验，数据库使用内存 SQLite，限速缓存使用内存测试替身；这不能代替此前真实 MySQL/Redis 集成测试，也不代表正式云端浏览器验收完成。测试控制接口只存在于 `tests/serve_backend.py` 中。

2026-10-12 验收：10 项全部通过，包括安全 Cookie、登录与刷新恢复、退出及旧 Cookie 拒绝、错误密码、重复提交、限速、连接失败、退出失败、停用账号、多标签页同步、缺少 CSRF 校验以及桌面/手机布局。故障提示测试部分采用浏览器网络故障注入。

截图位于 `.local/screenshots/`：登录页和工作空间桌面版、账号页及登录页手机版。截图使用一次性测试身份。

## 云端部署的下一步

当前前端尚未部署到 Kubernetes。下一步准备 Nginx 静态站点镜像及部署清单，并接入原计划的 Traefik 入口。Nginx 用来提供打包后的网页文件，Traefik 用来根据域名和路径将请求转发至前端或 API。

正式站点的页面与 `/api/` 需保持同源 HTTPS，后端 `AUTH_PUBLIC_ORIGIN` 与浏览器地址一致。需同步调整 API 入站网络策略，仅允许预定入口访问，并验证域名、证书和实际登录退出链路。不要使用 Vite 预览服务作为公网生产服务器，也不要通过关闭 Cookie/来源校验绕过 HTTPS 要求。

按当前协作方式，由助手准备并检查发布材料，用户执行关键发布步骤并亲自输入管理员密码。域名接入备案、DNS、证书仍需完成核验。
