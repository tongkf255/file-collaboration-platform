# 首次部署：由用户执行的步骤

> 历史操作说明：首次迁移、管理员初始化和 API 部署已完成，不要在普通接续或重启后整篇重跑。用户后续改为私有访问，当前允许来源是 https://localhost:18443；最新状态先读项目根目录 `项目交接.md`，下面的域名与阶段措辞仅属于首次发布材料。

本目录是首次发布材料，不是已上线的证明。实际镜像引用与摘要见发布目录 release-record.json；禁止替换为 latest。域名使用 https://tongkefan.xyz，公网入口、证书和华为云接入备案单独处理。

## 分工和组件

- 助手负责构建、摘要校验、两台计算节点预加载镜像、隔离测试和服务端 dry-run。
- 用户负责首次业务库迁移、交互初始化管理员、启动 API 和查看验收结果。分批执行，不把整篇文档一次性粘贴。
- ConfigMap 保存普通配置，Secret 引用现有密码；镜像不包含云密钥或账号密码。
- Job 是完成一次工作后退出的任务，此处用于数据库迁移。backoffLimit=0，失败不会反复自动改表。
- 管理员临时 Pod 保持 30 分钟供交互执行工具，完成后删除。数据库账号只挂载 app-password，不挂载 root-password，也不挂载云密钥。
- Deployment 管理持续运行的 API；第一版单副本。initContainer 在启动前只读检查表结构版本，API 本身不会自动建表。
- Service 提供集群内固定访问入口。本轮为 ClusterIP，没有 NodePort、Ingress 或公网端口。
- NetworkPolicy 限制连接：维护组件仅可访问 MySQL 和 DNS；API 可访问 MySQL、Redis、DNS 和 HTTPS。API 入站暂时拒绝普通 Pod，后续单独允许正式入口；kubectl port-forward 可用于授权管理员检查。
- 镜像为内容关联的唯一标签，imagePullPolicy=Never，必须已预加载到两台计算节点。新节点需要先导入相同镜像；后续接入镜像仓库后改为摘要引用。
- 容器使用非 root 用户、只读根文件系统、移除 Linux capabilities，不挂载 Kubernetes API 凭证。

## 第一步：检查材料、备份、迁移（控制节点）

发布材料预期位于 `/root/file-platform/releases/<发布编号>`，实际目录由本次结果给出。

```bash
cd /root/file-platform/releases/<发布编号>
sha256sum -c files.sha256
cat release-record.json
kubectl get pods -n file-platform
```

先确认材料完整、MySQL/Redis 正常，再备份当前数据库并检查备份：

```bash
bash backup-before-migration.sh
```

成功应显示备份校验 OK 和 BACKUP_READY 路径。脚本不会把 root 密码输出到终端。MySQL 的建表操作不能保证事务回滚，所以即使只是首次建表，也先保存可恢复的原库。

确认备份成功后：

```bash
kubectl apply -f 00-config.json
kubectl apply -f 10-migrate.json
kubectl wait --for=condition=Complete job/file-platform-migrate-0001 -n file-platform --timeout=180s
kubectl logs -n file-platform job/file-platform-migrate-0001
```

预期 Job Complete，日志 MIGRATION_OK。若失败/超时，先查看 Job 日志和 describe，不删除任务重跑、不执行 downgrade、不手工删表。

```bash
kubectl exec -n file-platform mysql-0 -- sh -ec '
MYSQL_PWD="$(cat /run/mysql-auth/app-password)" mysql -u fileapp -D file_platform -e "SELECT version_num FROM alembic_version; SHOW TABLES; SELECT COUNT(*) AS users_before_bootstrap FROM users;"
'
```

预期版本 0001_identity、用户数 0、原 ops_persistence_check 表仍在。此处暂停并查看输出，再进行下一组。

## 第二步：创建首个管理员（控制节点）

```bash
kubectl apply -f 20-admin.json
kubectl wait --for=condition=Ready pod/file-platform-admin -n file-platform --timeout=120s
kubectl exec -it -n file-platform file-platform-admin -- \
  python -m file_platform.operations bootstrap-admin --username admin --display-name '平台管理员'
```

密码在终端内输入两次，不回显、不放入命令参数；至少 12 个字符。成功显示 ADMIN_CREATED 与用户 ID。

工具只允许用户表为空时执行，已有任何用户则拒绝，不会通过重跑重置密码。创建用户与授予平台角色在同一事务中完成，并与迁移共用 MySQL 命名锁。平台角色不自动获得团队文件读取权。

```bash
kubectl delete pod file-platform-admin -n file-platform
```

## 第三步：启动 API 并检查（控制节点）

```bash
kubectl apply -f 30-api.json
kubectl rollout status deployment/file-platform-api -n file-platform --timeout=180s
kubectl get pods -n file-platform -l app=file-platform-api -o wide
kubectl logs -n file-platform deployment/file-platform-api
```

预期 API 1/1 Running。若卡在 initContainer，先检查迁移版本和数据库连通性，不跳过版本检查。

终端一启动回环端口转发：

```bash
kubectl port-forward --address=127.0.0.1 -n file-platform service/file-platform-api 18000:8000
```

该命令保持前台运行是正常现象。终端二执行：

```bash
curl -fsS http://127.0.0.1:18000/livez
curl -fsS http://127.0.0.1:18000/readyz
```

预期 alive、ready。完成后在终端一 Ctrl+C 结束转发。此处只是管理通道健康检查，不是正式浏览器登录；Secure Cookie 需要 HTTPS，公网登录将在入口和证书配置好后由用户验收。

## 当前边界

部署后也只有认证 API，没有前端、文件业务或完整审计界面。首次账号创建结果会打印到交互终端，完整持久化审计仍需后续实现。API 暂时关闭代理头信任；部署入口时应只信任真实代理，再验证来源限速，不可直接信任任意 X-Forwarded-For。

## 后续 M1 发布（2026-10-13）

生成器迁移 Job 已更新为 `file-platform-migrate-0002`，API 启动要求 `0002_spaces`。以下历史首次部署命令不应用于再次初始化管理员。M1 发布须先完成正式备份、隔离 MySQL 升级及并发验收，再运行新迁移 Job；不要执行 bootstrap-admin。入口保持当前私有来源配置，不能照抄历史公网域名。
