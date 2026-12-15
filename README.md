# 企业文件协作与运维平台

这是我在华为云上做的一个文件协作项目。用户可以在个人空间和团队空间管理文件、查看历史版本、生成缩略图。我用这套应用练习 Kubernetes 部署、异步任务故障处理和数据库备份恢复。

项目还在开发中。由于预算原因，原来的三台 ECS 已停用，云硬盘已被回收，目前没有在线演示。仓库保留了源码、测试和部署脚本。

## 主要功能

- **团队协作**：管理团队和成员，按角色和所在空间校验操作权限，记录操作日志。
- **文件管理**：上传、下载和更新文件，查看并下载历史版本。团队文件删除后可在 7 天内恢复，个人文件删除后不可恢复。
- **图片处理**：为指定版本的图片生成缩略图或压缩图片，查看处理状态、取消任务、重试失败任务并下载结果。

## 技术实现

前端基于 Vue 3、Vben Admin 和 Ant Design Vue，后端使用 Python 3.12 和 FastAPI。文件内容保存在华为云 OBS，MySQL 保存文件版本、权限和任务状态。

图片处理通过 Celery 和 Redis 异步执行。提交任务时会记录输入文件的版本，所以即使用户随后更新了原图，已经排队的任务仍会处理提交时选定的版本。

```mermaid
flowchart LR
    Web[Vue] --> API[FastAPI]
    API -->|文件读写| OBS[(OBS)]
    API -->|元数据与任务| DB[(MySQL)]
    DB -->|待投递任务| D[Dispatcher]
    D --> Q[(Redis)]
    Q --> W[Celery Worker]
    W -->|读原图、写结果| OBS
    W -->|更新任务状态| DB
```

原集群由 1 个控制节点和 2 个计算节点组成，使用华为云 SWR 管理镜像。API 运行两个副本，控制面、MySQL 和 Redis 仍存在单点故障风险。

## 本地开发

当前前端在 [frontend-vben/apps/web-antd](frontend-vben/apps/web-antd)，业务代码集中在 [src/platform](frontend-vben/apps/web-antd/src/platform)。仓库里的 `frontend` 目录保留了早期界面和测试工具。

### 运行前端测试

使用 Node.js 24，在仓库根目录执行。下面这组测试只依赖 Node.js 内置模块，无需启动后端。

```sh
node --test frontend/tests-vben/business.test.mjs frontend/tests-vben/files.test.mjs frontend/tests-vben/session.test.mjs
```

测试覆盖会话切换、权限加载、上传和下载等逻辑。例如，文件下载过程中切换账号，前端会阻止旧账号的下载继续执行。

### 构建前端

需要 Node.js 24.12 或更高的 24.x 版本、pnpm 11.16.0。在仓库根目录执行以下命令。

```sh
cd frontend-vben
pnpm install --frozen-lockfile
pnpm -F @vben/web-antd run build
```

构建产物在 `frontend-vben/apps/web-antd/dist/`。登录和文件操作需要连接后端，单独打开静态页面无法使用这些功能。

### 后端配置

服务依赖 MySQL、Redis 和 OBS。参考[环境变量示例](backend/.env.example)配置连接信息和密钥文件路径。数据库结构由 [Alembic 迁移脚本](backend/migrations/versions)管理，启动 API 不会自动创建表。

仓库不包含原环境的凭据、业务数据和私有连接配置。重新部署前需要替换示例桶名和前端存储密钥，确认镜像可用，并在隔离环境验证备份。

## 部署与恢复记录

- 2026 年 10 月，在测试环境中验证了 Worker 中断恢复、消息补发和重复投递处理。另在隔离数据库中恢复了 27 张表，校验结果与源表一致。
- 2026 年 11 月，完成双副本 API 发布，验证了文件上传、下载和图片处理。当时部署的数据库版本为 `0007`。

详细记录见 [图片任务故障恢复](docs/recovery.md)。部署和运维相关代码见 [发布流程](ops/deploy/RELEASE.md)、[数据库备份与恢复](ops/backup) 和 [服务账号权限](ops/iam)。

## 后续计划

- 核实 OBS 备份和 SWR 镜像是否仍可用，重建测试环境。
- 验证文件操作权限迁移 `0008`、备份调度和首页改动。这些修改已在仓库中，尚未完成集成验收。
- 完成运维工作台，增加服务监控、告警和备份记录查询。

## 致谢

前端使用 [Vue Vben Admin](https://github.com/vbenjs/vue-vben-admin)，保留了[上游许可证](frontend-vben/LICENSE)。开发过程中使用了 Codex 和 DeepSeek Harness 辅助。
