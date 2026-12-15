# 离线发布兼容性预检

`release.py` 只读取本地 JSON 并检查声明的一致性，不连接集群、不执行迁移、发布或回退，也不授予操作权限。现有 M3 本地镜像标签和源码摘要不能代替 OCI 镜像 digest；没有真实镜像 digest 和兼容测试记录时，应拒绝登记，不填写虚构值。

```powershell
backend/.venv/Scripts/python.exe ops/deploy/release.py --candidate candidate.json --current current.json --db-revision 0006_image_jobs --retained-task-formats retained.json --verified-pairs pairs.json
```

回退增加 `--rollback`。返回码 0 只表示离线规则通过，2 表示输入或兼容性不满足要求。当前数据库 revision、当前清单和保留任务格式必须由调用者现场采集；空任务列表必须是明确的 `[]`，不能省略文件。

## 清单字段

2026-10-29用户选择支持未提交源码归档登记。此类清单增加严格的 `source` 对象：`kind=archive`、`archive_sha256`（实际构建源码tar归档的64位SHA256）、`git_baseline`（与git_sha一致）。该模式下git_sha仅是来源基线，不表示归档等于该提交；版本身份由完整清单哈希及源码归档摘要确定。未带source的既有清单保持原行为。预检只校验声明格式，调用方必须实际回读归档并核对摘要；额外前端构建归档应另行绑定，不能用后端归档代替。

每份清单要求：

- `release_id`、40 位小写 `git_sha`、`backend_code_version`、`api_contract_version`。
- `images` 对象，包含 `frontend`、`api`、`worker`，均为 `仓库@sha256:64位小写十六进制`。首版 API 与 Worker 必须使用相同引用。
- `produced_task_schema_version` 字符串及非空 `consumed_task_schema_versions` 数组。
- `migration_head`、非空 `db_schema_compatibility` 数组；后者是明确 revision 集合，必须包含 head。只做相等/集合成员比较，不推测 revision 顺序。
- `migration_kind` 为 `none`、`additive` 或 `destructive`；普通预检拒绝候选破坏性迁移。
- `previous_compatible_release` 字符串或 null，以及布尔 `rollback_allowed`。回退由当前版本允许，且目标必须是当前版本登记的前一兼容版本。破坏性迁移后的普通回退被拒绝。

除镜像引用外，上述版本字符串只接受字母、数字、点、下划线、连字符。清单可携带构建时间、扫描报告等额外元数据；它们也纳入清单哈希，但本工具不解释或验证这些字段。

## 兼容证据输入

`retained.json` 是仍需处理的任务参数格式字符串数组，包括数据库中排队/执行中的任务格式，不能只检查队列消息是否含 job_id。

`pairs.json` 为数组，每项必须含下列字段；此处是字段说明，不提供冒充实测的发布清单：

| 字段 | 含义 |
| --- | --- |
| `from_manifest_sha256` | 当前完整清单的规范化 SHA256 |
| `to_manifest_sha256` | 目标完整清单的规范化 SHA256 |
| `db_revision` | 此组合经过验证的明确数据库 revision |
| `task_schema_versions` | 此组合经过验证的任务格式数组 |
| `scope` | 固定为 `all_mixed_components`，声明覆盖旧/新前端、API、Worker 的混合组合 |
| `evidence_ref` | 真实兼容测试报告引用，不能为空 |

清单哈希由 `manifest_hash()` 计算：JSON 按键排序、分隔符为逗号/冒号、ensure_ascii=true、无空白，再对 UTF-8 字节取 SHA256。清单内容改变需要新的证据绑定。匹配有方向，发布证据不能自动当成反向回退证据。新旧 Worker 都必须支持保留任务和两个版本可能产生的全部格式；本工具不提供跳过混合兼容性的维护开关。

**限制：** 工具不会打开或鉴真 `evidence_ref`，不执行镜像内版本、迁移文件、API/任务契约测试，也不验证仓库允许列表、签名、扫描、协调锁、停写、租约、权限、资源余量、实际组件状态或业务探测。完整 M4 发布仍须实现并验收这些独立步骤。预检通过不是部署成功证明；单元测试中的示例记录仅为合成测试输入。

验证命令：`backend/.venv/Scripts/python.exe -m pytest ops/deploy/test_release.py -q`。

2026-10-24单组件接线：`release_component.run_release_component`仅在既有FROZEN下串联实际DB修订/全部保留任务格式读取、manifest兼容预检、单次条件镜像patch和限时rollout。保留组件intent及两个维护子步骤；回退必须提供反向兼容证据并登记rollback。使用可信控制端固定互斥锁、私有持久目录与受保护kubeconfig；异常不重放、不开放。`rollout.py`验证完整Deployment spec、当前模板ReplicaSet、Pod归属/实际镜像digest/Ready及API跨节点；仅支持本项目单平台镜像digest，不替代业务探测。

隔离探针已完成正向/反向切换及坏镜像失败保留（m4-component-running.json exit0，namespace清理）。兼容证明是明确标记的合成输入，无正式或业务验收含义。完整发布、首次激活、业务健康和开放仍待接线。全量856通过/69跳过/37子测试，独立静态审查无确认P1/P2。2026-10-24 09:13已按用户要求暂停，恢复时优先核对备份时效，见项目交接顶部。

2026-10-24下午真实兼容边界：旧M3镜像check-schema仅接受0006，新M4候选仅接受0007；四格真实镜像/MySQL测试通过，namespace清理。不能登记M3/M4的普通混合滚动兼容证明，也不能在0007上直接换回M3镜像。用户确认首次停机启用失败时保持维护并修复；普通回退只用于经过真实业务验收的兼容M4版本。此次schema测试不覆盖业务兼容，早前正反向探针报告仍为合成兼容输入。

首次发布准备可调用`run_workload_step(...,image=<固定摘要>,enable_maintenance=True)`：仅publish动作、已观察零副本的API/Worker/Dispatcher；将新镜像和显式MAINTENANCE_ENABLED=1、JOBS_ENVIRONMENT_ID、JOBS_ENVIRONMENT_BINDING写入模板，副本数不变。必须先由可信调用方核对0007、权限、旧节点进程隔离；此函数不替代这些证明。原有其他env值不会复制进审计。真实条件patch和零Pod验证已通过，尚未连接完整首次启用/启动/业务开放流程。

维护账号现需仅读取image_jobs.environment_id/task_schema_version两列；真实受限账号已验证可完成database_state且整行/请求摘要/更新/删除拒绝。本轮仅变更授权生成代码，未更新正式账号。精确测试和最新现场状态见项目交接顶部。

2026-10-24晚间新增`initial_start.run_initial_start`：在已有FROZEN/有效owner下，读取实际0007和全部保留任务格式（本版本仅支持1），核对零副本已观察、候选digest、主容器与初始化容器显式维护绑定。API还必须已有render.py中的双计算节点affinity/topologySpreadConstraints，禁止固定nodeName或自定义scheduler；不会自行安装调度配置。API固定启动2副本，Worker/Dispatcher固定1副本，Web/Cleaner不在此接口范围。启动只发一次UID/resourceVersion条件scale，再登记独立publish子步骤等待原Deployment及实际Pod就绪；失败保留intent/待核对状态，不重试、不回退、不开放。

这是受信任控制端库接口，不是首次激活完整CLI。调用方仍须完成旧进程隔离、候选真实性/契约验收、数据库账号权限与调度清单安装；传入digest不等于工具验证过镜像内维护实现。必须先完成零副本准备并重新采集已观察的新对象版本，不能在同一快照上先改模板再启动。返回`GUARDED_START_CONFIRMED`仅表示组件就绪，`business_verified=False`，不能作为退出维护的verify证明。

真实隔离`auth-check-a50806e8`验证零副本模板准备→启动→两副本分散两节点、FROZEN保持与重复拒绝；实际exit0/namespace已删除，见`.deployment-work/m4-startup-evidence.json`及`m4-startup-rollout-evidence.json`。该Pod运行sleep探针，无业务凭据，无API/Worker实际业务验收含义。完整首次启用仍待权限安装、调度变更、Cleaner/备份程序及真实业务健康检查串联。

2026-10-25补齐零副本API调度安装：`run_workload_step(..., image=<固定摘要>, enable_maintenance=True, prepare_api_scheduling=True)`在同一次条件patch内安装固定双计算节点affinity/topologySpreadConstraints，同时准备镜像与门禁。要求已观察API零副本、固定app标签，无nodeName、非空nodeSelector、自定义scheduler或额外Pod亲和约束；不支持的原配置须单独审查，不能自动抹掉后继续。原有nodeAffinity及拓扑分散规则会替换为本项目固定策略；其他模板字段和副本数不变。之后必须重新读取并等待新代次已观察，再调用`run_initial_start`。

真实隔离`auth-check-92e6ff3a`已从旧单节点约束/无分散规则出发，验证准备保持零Pod、启动后2Ready/2节点、环境FROZEN与重复启动拒绝，exit0/namespace清理；证据`m4-placement-evidence.json`与`m4-placement-rollout-evidence.json`。仍是无业务凭据sleep探针，不代表完整首次发布或业务健康验收。

`initial_components.run_initial_components`串联三业务组件阶段。调用方须先完成权限安装和实际身份验证、候选契约验证、旧进程隔离；传入已有FROZEN所有权及可信目标。函数持有全程控制端互斥锁，先读取并预检API/Worker/Dispatcher全部零副本对象，再保存整体intent，逐项准备并观察模板；全部准备完成后才按API、Worker、Dispatcher顺序启动。启动子函数在外层已持锁时使用内部未重复获取锁的调用，数据库所有权检查保持不变。

每次模板观察要求原UID与完整spec不变、控制器已观察代次且仍为零副本。启动均使用新阶段的实际resourceVersion；发生条件更新失败不获取新版重试。所有组件启动后另登记publish汇总步骤，复核三个rollout及数据库状态，再以维护所有权提交证据。失败不继续后续组件，不自动回退、重试或开放；首次整体intent保留，不能删记录重放。返回`INITIAL_COMPONENTS_READY/business_verified=False`仅表示组件阶段就绪，不能代替业务verify或`complete`。

该阶段不包含迁移、备份程序安装、Web/Cleaner更新、实际HTTP/Service及文件业务探测。权限安装父步骤与本阶段已分别接线，完整首次启用CLI及其健康/开放条件仍需贯通。
