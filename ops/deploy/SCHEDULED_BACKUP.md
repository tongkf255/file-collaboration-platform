> 2026-11-15：M4协调调度已于11月2日正式安装。下面10月18日“未安装”内容为历史记录。当前新增P0-02到期判断仅本地实现未部署：共享动作锁内验证同环境备份，以北京时间每日03:00为计划点，未到期跳过维护；缺失/损坏/未来时间清单预检失败。旧清单无source_server_uuid时依赖环境与binding，不冒称UUID保护。106项本地测试通过、3平台条件跳过；尚待Linux并发及隔离验收。发布强制备份不变。

# 定时备份维护入口（M4 本地实现，未安装验收）

`scheduled_backup.py` 是控制节点 root 服务入口，按模块运行，不接受命令行参数。它只支持现有正式备份脚本的固定目标：`file-platform` namespace、`mysql` 服务/3306、`file_platform` 数据库、北京四 OBS endpoint 及当前固定备份桶。它拒绝隔离 namespace、其他数据库/桶或业务桶与备份桶相同的配置，不会把未传入底层备份脚本的参数伪装成支持。不能用它直接做隔离环境验收。

当前只完成本地代码及替身依赖测试，尚未安装 service/timer、切换现有备份调度或运行正式维护。正式仍为 0006 时不适用。首次 0007 启用、维护身份授权、部署带维护门禁的应用、可信 kubeconfig、依赖安装和真实联调必须先完成。

配置固定读取 `/etc/file-platform-backup/schedule.json`。配置、数据库密码文件、OBS 凭据文件必须为 root 所有的普通文件、权限 0600；拒绝符号链接，父目录也须为 root 所有且不允许组或其他用户写入。备份目录必须已存在、root 所有且权限 0700，父目录受同样保护。安装代码和 Python 环境也应仅由 root 管理。

配置顶层字段严格为：

| 字段 | 内容 |
| --- | --- |
| resource_config | `jobs.RESOURCE_FIELDS` 的九个完整资源字段；必须与运行中 API 真实配置一致 |
| binding | 从 resource_config 计算的 `resource_binding` 摘要，不能手写猜测 |
| mysql | host、port、database、user、password_file；user 必须为 filemaintenance，password_file 是绝对路径；host/port 为控制节点可达的维护连接地址，可以不同于 Pod 内服务地址 |
| release | 当前 API 镜像完整引用；预检同时比较 API 和 check-schema initializer 的镜像 |
| backup_bucket | 固定 `example-file-platform-backup`，与业务桶独立 |
| directory | 已有备份归档目录绝对路径，其中 last-success.json 必须指向可真实回读的 READY 对象 |
| obs_read_credentials | 单独的 OBS 读身份凭据绝对路径，JSON 仅含 ak、sk；与固定备份写凭据 `/etc/file-platform-backup/obs.json` 的路径及 AK 均须不同 |

维护连接使用 mysql+pymysql、NullPool，连接/读/写超时各 3 秒。独立读凭据的 IAM 只读权限须由安装者配置和核验；不同 AK 与成功读取不能证明该身份没有写权限。预检不会测试 OBS 写入权限，也不证明已完成恢复演练。

执行顺序：校验配置和本地文件 → 核实维护数据库名称、账号、OPEN 状态、绑定及 server_uuid → 从实际 API Deployment 校验镜像并在 API 容器读取 0007/OPEN/绑定/同一 server_uuid 和 readyz → 用独立读身份下载已有备份及远端清单并核对摘要 → 才调用 `run_scheduled_backup` 登记维护。readyz 的 Redis 检查范围仍为认证 Redis，不覆盖全部任务组件。预检是当时观察，后续实际动作仍可能失败。

调度核心负责排空、冻结、备份子步骤、固定健康采集、verify 与重新 OPEN。发生异常不得自动重放、接管或清除已有维护状态。入口只输出简短 JSON 状态，失败时包含 PREFLIGHT 或 MAINTENANCE 阶段及 automatic_replay=false，不输出配置、数据库异常或子进程 stderr。PREFLIGHT 失败不会开始新的维护；MAINTENANCE 失败须核对协调记录和实际进程，不能仅凭退出码推断业务状态或外部请求结束。

本地验证：

```powershell
backend/.venv/Scripts/python.exe -m pytest ops/deploy/test_scheduled_backup.py ops/deploy/test_maintenance_health.py backend/tests/test_maintenance_schedule.py -q --tb=short
```

2026-10-18：84 passed，其中 CLI 45 项；在 Windows 使用文件权限及进程/数据库替身，另直接执行 API 探测脚本验证拒绝路径。这不是 Linux 权限实测、真实 OBS/MySQL 联调或正式定时备份验收。
