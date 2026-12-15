# 当前身份数据库备份

## M4 本地接入（2026-10-17，尚未正式安装）

正式环境仍运行 0006。当前源码已列入 0001—0007 的必需表，0007 新增四张维护协调表。0007 导出必须传入 `--maintenance-receipt`，该 JSON 文件使用与凭据文件相同的 root 所有、0600、禁止符号链接规则，但不含密码。字段为 environment_id、binding、operation_id、owner、maintenance_epoch、step_id，必须对应当前 FROZEN 环境与 RUNNING 的 backup 子步骤。

导出前后、OBS 每次上传前及回读校验后复核授权；上传阶段另持有 schema 命名锁并复核版本。失败不推进本地 last-success。指定 receipt 时不按近期成功跳过，父维护需要本次新备份。0006 无 receipt 的原有备份路径保留。定时任务目前尚未接入自动取得维护权的执行器，不能只发布 0007 数据库和本脚本就宣称调度已完成升级。

`file_platform.maintenance_backup.run_backup_step` 是控制节点的父步骤集成函数：先登记执行意图、保存专属 receipt，再调用固定安装路径的备份工具；核对当前步骤、发布标识、清单、last-success 和本地 dump SHA256 后才结束子步骤。异常进入 RECOVERY，数据库不可达时保留 RUNNING；不自动重试或开放业务。它尚未接入正式调度/完整发布执行器，也不代表恢复演练通过。

检查无法撤回已经发出的 OBS 请求。远端 READY 清单不能单独证明维护步骤已完成；断线或接管时须确认旧进程隔离，并结合本地成功记录、持久步骤与对象校验核对。备份清单包含原维护状态，恢复环境必须重新绑定并按恢复流程处理，不能直接接入正式任务消费。

本轮本地备份与父步骤测试 23 项通过；真实隔离 MySQL 共 12 项通过，包括 receipt 的大小写、特殊字符、旧 epoch、恢复状态与接管后拒绝。隔离测试未执行正式导出或 OBS 上传，不能扩大为正式端到端验收。下方安装和历史验收说明保留用于追溯。

仅备份 `file_platform` 的已审查版本 `0001_identity`、`0002_spaces` 或 `0003_directory_admin`（身份、空间和审计），不包括未来文件 OBS 桶、Redis、Kubernetes 或节点恢复。READY 表示导出、压缩和 OBS 上传下载 SHA256 校验完成；**不代表隔离恢复演练通过**。备份含密码哈希与会话数据，不得输出 SQL、公开对象或放入 Git。

## 安装（控制节点 root）

依赖：Linux Python 3.10+、现有 `/opt/file-platform/obs-tools/bin/python` 的 `esdk-obs-python`、kubectl 与 `/etc/kubernetes/admin.conf`；MySQL Pod 的 mysql/mysqldump。没有新 pip 依赖。确认 Python 路径后再安装 unit。

1. 创建 `/opt/file-platform-backup` 和 `/etc/file-platform-backup`，root 所有、0700。安装本目录 `backup.py` 和 `verify_restore.py` 至前者（0600）。
2. 独立备份凭据文件 `/etc/file-platform-backup/obs.json` 为 root:root、0600，格式 `{"ak":"...","sk":"..."}`，通过安全传输准备，不在终端输出。可用 `--credentials` 指定其他路径。拒绝符号链接和宽松权限。
3. `/etc/file-platform-backup/release.env` 保存 `BACKUP_RELEASE=实际已部署API镜像或发布标识`，root:root、0600。每次 API 发布同步更新；不能使用待部署版本替代实际版本。
4. 安装两个 unit 至 `/etc/systemd/system/`，执行 `systemd-analyze verify /etc/systemd/system/file-platform-backup.service /etc/systemd/system/file-platform-backup.timer`，然后 `systemctl daemon-reload`。
5. 人工首次验收：`systemctl start file-platform-backup.service`；检查退出码、日志 `BACKUP_READY`，本地 `last-success.json` 及 OBS 对象，不打印 SQL。再启用 `systemctl enable --now file-platform-backup.timer`。`systemctl list-timers file-platform-backup.timer` 查看触发时间。

每日北京时间 03:00 与开机五分钟触发；Persistent 补日历漏跑，每小时额外重试网络/启动失败。文件锁防同机并发，最近真实成功不足 24 小时跳过；因此小时重试不会产生小时备份。强制现场验证可直接运行 Python 脚本并加 `--force --release 实际版本`。

## 一致性、失败和验证

导出期间保持与迁移/bootstrap 共用的 `file-platform-schema-bootstrap` MySQL 会话命名锁；锁被占用立即失败，导出结束再次确认锁归属。只接受 InnoDB，使用 single-transaction，正常认证写入可继续。手工 DDL 也必须遵守同一维护锁。密码在 Pod 内读入环境变量，不作为命令行参数传递。

本地目录默认为 `/root/backups/mysql/identity`，每次生成独立目录、gzip、`.sha256`、包含版本/时间/发布标识的 manifest。上传 dump 与 sha256 并逐个下载验证后才上传 READY manifest，再验证 manifest；只有全部通过才更新本地 `last-success.json`。OBS SDK 错误不输出潜在敏感异常。失败保留文件并非零退出，不更新成功时间；被 systemd 超时杀死的运行保留 IN_PROGRESS，也不算成功。若最后 manifest 上传成功而读回失败，远端可能已有 READY manifest，以本地成功记录及再次下载核验为准。

不删除任何 OBS 或历史本地对象；IAM 无需 delete。当前小数据库一次读入内存上传，未来数据扩展前须重审备份范围、内存、保留周期及告警。

验收应额外在独立 MySQL 实例恢复，核对迁移版本、身份表、用户状态和角色绑定数量；禁止在生产库执行恢复，也不打印管理员密码哈希。恢复演练结果单独记录，manifest 的 `restore_check_required=true` 保留该边界。

本地无云依赖测试：`python -m unittest discover -s ops/backup -p test_backup.py`。测试覆盖 OBS 成功/拒绝/损坏路径、成功年龄跳过和维护锁拒绝/丢失；真实 kubectl/mysql 持久会话与 systemd 行为仍需部署验收。

2026-10-13 旧版现场验收：持久 MySQL 锁互斥及释放、真实导出与 OBS 下载校验、timer 启用和重复执行跳过通过；`verify_restore.py` 从 OBS 下载并恢复到临时隔离实例，11 张表 checksum 与源库一致。这是 `0001_identity` 的历史证据，不能替代 M1 的重新验证。完整结果见根目录当日修复记录。

## M1 恢复演练边界

`verify_restore.py --source-stable` 支持上述三个 schema。多用户、多团队使用源库实际计数，不再要求一个活动用户或一条角色绑定。检查备份、恢复库与源库 revision 一致，基础身份表齐全；M1 额外要求 spaces、audit_events 和 users.must_change_password。所有实际表（含额外历史表）均比较行数和非 NULL 的 MySQL checksum，报告记录实际数量；源库只查询。

`--source-stable` 是操作者对稳定源库窗口的明确声明，不会自动停止业务：必须先暂停所有业务写入（包括登录、退出和会话更新），以实际已部署 release 强制新备份，再保持停写运行恢复校验，最后恢复业务。命名维护锁只防迁移/bootstrap/备份并发，不能挡住普通业务写入；脚本再次读取源库以拒绝可见变化，但不代替停写。旧备份在源库已变化或完成迁移后不能与当前源库比较；保留该备份，另作历史恢复方案，不修改源库来凑一致。

恢复仅写入临时隔离 MySQL，事件调度关闭，命名空间在结束后清理。该脚本不做生产切换，不使旧会话失效，也不覆盖 OBS 文件或完整灾难恢复。新增本地测试覆盖 revision 白名单、必需表和字段、动态计数与 checksum 拒绝路径；本地测试不证明云端恢复成功。发布时须同步安装两个脚本，保存迁移前备份和迁移后强制新备份与隔离恢复证据。

0003_directory_admin 额外检查 users 和 teams 均有 deleted_at；业务删除保留的记录同样进入备份并验证表计数/checksum。备份恢复不等于业务界面支持撤销删除，不得直接在生产降级字段或覆盖恢复。

## M4 绑定备份阶段（2026-10-26）

`ops.deploy.backup_stage.run_bound_backup`将既有FROZEN备份步骤显式绑定context、集群/namespace UID、SQL实例UUID、数据库、备份桶、程序和私有归档目录。维护父步骤支持受控target参数，实际传入子程序并核对清单中的UUID/namespace/scope/bucket；完成前重新核对目标及维护状态。隔离目录解析后必须处于本次/root/auth-check-*目录内。失败保持待核对，不自动重试或开放；旧无target路径保持原行为。

auth-check-ace6faaf真实联调完成组件、HTTP和新备份共13步骤，实际test_auth导出及OBS上传/回读通过，FROZEN保持、namespace删除、exit0。中午额度中断恢复时再次只读验证同一份本地和OBS清单/文件摘要一致，未重跑备份。证据`.deployment-work/m4-bound-backup-evidence.json`和`m4-bound-backup-reconcile-20261026.json`。这不是独立恢复演练，也不是正式备份调度升级；正式仍0006。后续目录规范化拒绝分支通过本地回归，没有额外生成云端备份。

2026-10-26 15:38归档恢复：既有test_auth/0007备份经独立读取凭据下载校验后，在auth-check-25e2003d临时MySQL成功导入，验证30表、事件调度OFF、无业务SQL账号及FROZEN/backup RUNNING记录；namespace删除、exit0。仅验证既有归档可导入及必要状态，不与已删除原库比较，也不能据此开放业务。证据`.deployment-work/m4-archive-restore-evidence.json`。独立读取文件已部署，正式writer/调度未改。
