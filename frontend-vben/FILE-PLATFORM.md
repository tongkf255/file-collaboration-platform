> 最新验收：M1已发布，浏览器22项、会话/业务14项通过；详见根目录M1验收与接续-2026-10-13.md。

# 文件协作平台前端（Vben）

当前选用 Vben Admin 的 Ant Design Vue 应用作为前端基础。正式业务入口为 `apps/web-antd/src/main.ts`，业务源码集中于 `apps/web-antd/src/platform/`；上游其他示例应用保留供参考，不构建、不发布。原 `../frontend` 页面已被此版本替代，暂保留用于回退和复用隔离浏览器验收工具。

## 来源与调整

- 上游：https://github.com/vbenjs/vue-vben-admin
- 下载源码修订：`4634655c621338abd97386350e5dc3d9119dab2c`，来自 GitHub 源码压缩包注释。
- 原始压缩包 SHA-256：`18078bd93323a25e1edd88b28da2b26ced34f38d56ebb5277cdb886744d9f9a4`。
- 保留上游 MIT LICENSE，静态产物附带 `LICENSE-vben.txt`。上游根版本标记 5.7.0，应用包标记 5.8.0，精确来源以以上修订为准。
- 使用真实 Vben BasicLayout、AuthPageLayout、导航和主题系统，以及 Ant Design Vue 的表单控件、按钮、卡片和提示。
- 用户明确要求不使用自拟品牌和 Logo：已取消页面品牌、Logo、图标页签品牌及登录插画，标题采用功能名称“文件协作平台”。
- 登录与退出仍调用原 FastAPI 同源接口，保留 Secure/HttpOnly Cookie、来源与 CSRF 校验。Pinia（界面状态管理工具）不启用持久化插件，不保存身份凭证。Vben 的主题/布局偏好可以保存在浏览器中。
- 页面入口没有演示账号、模拟通知或统计脚本，不调用上游模拟登录；关闭 mock 插件、PWA、更新检查及不需要的设置功能。布局用到的两个 Iconify 图标在本地注册，验收中没有外部资源请求。
- 本地 M1 版本提供个人/团队空间、团队及成员管理、用户创建与启停、操作审计、首次登录改密；文件上传下载和运维业务仍待开放。菜单按权限显示，后端始终负责授权。下方正式部署记录仍是此前快照，不代表本地 M1 已发布。

## 构建与检查

使用 Node.js 24 和仓库声明的 pnpm 11.16.0。以下命令从本目录执行：

```powershell
$env:CI='true'
corepack pnpm install --frozen-lockfile
corepack pnpm -F @vben/web-antd exec vite build --mode production
corepack pnpm -F @vben/web-antd exec vue-tsc --noEmit --skipLibCheck -p tsconfig.platform.json
```

生产产物为 `apps/web-antd/dist/`，只发布此目录。不要把整个 monorepo（包含多个应用与共享包的源码工程）、测试工具或开发服务器发布到公网。

类型检查面向当前应用入口和 platform 业务目录，不代表所有未接入的上游示例应用均完成验收。构建后主要 JS 块约 1.81 MB（未压缩）；正式静态服务器需开启传输压缩，后续业务增多时按页面拆分加载。

## 浏览器验收

在 `../frontend` 执行：

```powershell
npm ci
node --test tests-vben/session.test.mjs tests-vben/business.test.mjs
npx playwright test -c playwright.vben.config.js
```

测试需要已有后端 Python 虚拟环境、cryptography 和 Edge。自动启动仅监听回环地址的 HTTPS 预览和隔离 FastAPI，使用随机测试账号，结束后停止服务。TLS 忽略错误只针对本机测试证书，不更改正式配置。

2026-10-13：生产构建、业务类型检查、14 项浏览器测试及 10 项确定性会话回归全部通过，修复了此前审查发现的主题动画取消和会话边界问题。修复经过先失败再通过的回归验证及独立复核，结果见根目录《修复验收与项目进度-2026-10-13.md》。截图保存于 `../frontend/.local/screenshots-vben/`。

同日 M1 本地续作：构建和业务类型检查通过，浏览器 21 项、会话及业务请求回归 14 项通过。新增真实 API 用户/团队/成员角色、启停、最后负责人保护、首次改密、两团队和个人空间隔离、撤权立即拒绝、审计及失败重试流程。通过失败回归修复了跨标签换号后旧管理数据残留、旧会话请求返回后权限回写，以及旧表单借新 Cookie 继续提交的问题。业务请求在 CSRF 获取及响应读取后重新检查本页会话版本；账号变化时重建业务页面。M1 截图以 `m1-` 开头。

测试数据库是 SQLite，Redis 是内存替身；故障提示用网络注入。这是前端与实际认证代码的本地验收，不代替正式 MySQL/Redis 或云端 HTTPS 验收。正式管理员密码未读取、未使用。

## 当前部署边界

2026-10-13：最新版本 **web-9e620a127745** 已发布计算节点02，使用内部 ClusterIP HTTPS 服务。正常证书验证的 Edge 已加载最新正式登录页，未登录 me401/csrf200，无页面错误。本机通道使用原生 SSH 和专用受限账号，云端回环转发由 systemd 管理，断开重连验证通过。访问步骤见根目录 `access/README.md`。

Redis 和 API 也在计算节点02，MySQL 在计算节点01。三节点 Ready、数据卷 Bound、API readyz 成功。网页启动的 DNS 依赖已修复并隔离验证；网页容器替换时转发服务有短暂重启窗口，不保证无中断发布。

用户选择“平时只供本机访问，需要时再给访客演示”，当前地址为 https://localhost:18443，没有网站公网入口。未恢复被卡巴斯基终止的后台 PowerShell 脚本；用户目前关闭了卡巴斯基，未宣称防护开启时兼容性已验证。正式管理员密码由用户自己输入，临时访客入口仍待后续实施。
