# M4 维护登记工具（本地草稿，未启用到正式环境）

## 2026-10-23当前状态（覆盖以下历史草稿）

正式仍0006。首次外部停写及原M3恢复已实测；两缺失OBS文件经用户授权修复并读回验证，旧共享桶测试清理脚本本地已禁用。0007维护表和新API尚未发布。

owner_deadline仅在本地未发布0007增加。心跳要求当前operation/owner/epoch与未过期租约；失效不自动OPEN。排空轮询续期300秒；备份和后续迁移步骤使用900秒阶段授权，备份子进程仍600秒超时；健康验收前再次续期300秒。无后台无限续期线程。超期可能留下已提交DDL或尚存子孙进程，必须核实真实状态、显式RECOVERY后接管，不能将超期视为终止证明。旧API镜像不包含新列与逻辑，禁止用于当前0007发布。

20时完整本地809项通过，真实隔离MySQL22项通过；这些不是正式0007/完整发布验收。

## 2026-10-21 最新接线状态

以下更新优先于下文较早的草稿说明。正式仍为0006；未安装首次维护CLI，也未开始正式停写。

控制节点入口现支持 `audit|isolate|activate`，固定读取root私有`/etc/file-platform-maintenance/initial.json`。新增`migration_job`配置只含固定节点名和SWR API摘要镜像；不接受tag或任意仓库。`isolate`还读取root私有`/etc/file-platform-maintenance/entry-ca.pem`，仅完成外部停写，不自动迁移或开放。完整首次隔离仍待真实联调。

`activate`在真实collector准备、数据库实例核对和新备份/OBS读回后，创建一次独立迁移Job。控制节点保留`initial-parent-*`与`initial-job-*`记录；所选计算节点必须预先建立root所有/0700的`/var/lib/file-platform-maintenance/initial/<environment>`，Job只将这个目录挂载为`/journal`。不可使用临时emptyDir代替持久记录，也不可在重试时换目录绕过已有intent。

Job只持有filemigrate密码文件，不挂载集群管理、SSH或OBS凭据。模板使用维护网络标签，匹配正式环境的DNS/MySQL出站策略及MySQL入站规则。子程序收到管理员绑定Pod UID的START后才连接数据库；每次迁移证据通过单次attach通道向控制节点实时索取。父采集器逐轮核对确切Job/Pod/容器/不可变源码，检测替换、重复、重启或新增容器即拒绝。

子程序与Alembic使用同一MYSQL目标、固定filemigrate和密码文件路径；不把密码内容写入环境变量。任务成功须同时满足FROZEN回复、attach正常退出、原Job Complete及原Pod容器exit0。断线后不重连、不重放、不自动删资源或开放业务。`*-stopped.json`仅保存异常类型及调用位置，不保存异常消息、SQL或局部变量；它不表示DDL一定未执行，仍须查询实际revision、表结构、协调状态和持久intent。

隔离auth-check-c643f133已实际完成Job内0006→0007、保持FROZEN和拒绝重复Job，exit0且namespace删除；该轮外部隔离及OBS证据是测试替身。随后发现正式网络标签遗漏并修正，使用正式网络策略副本的复验结果以项目交接最新记录为准。传输、专用账号或单项Job通过均不等于首次维护全流程验收。

正式环境仍为 M3 / 0006。当前 0007 草稿新增四张协调表；首次启用需要先隔离旧程序、确认备份，再执行新迁移及授权，不能直接使用旧发布脚本。

`python -m file_platform.maintenance_cli --environment <环境标识> --binding <绑定摘要> status` 查询环境状态、在途业务登记和当前维护步骤。数据库连接沿用 `MYSQL_*` 配置，密码只从 `MYSQL_PASSWORD_FILE` 读取。专用维护身份为 `filemaintenance`，目标 Secret 为 `mysql-maintenance-auth`；这些授权仅在隔离环境验证，尚未安装到正式环境。

工具只操作数据库中的协调记录，不运行备份、迁移、kubectl 或健康验收，不验证证据文件的真实性。命令返回成功表示记录已写入，不表示外部动作已完成。

| 命令 | 条件及作用 |
| --- | --- |
| register | 既有图片任务环境必须绑定一致且不处于恢复模式；重复调用不改变维护状态 |
| begin | 使用新的 operation/owner，OPEN 转为 DRAINING，返回 epoch |
| freeze | 排空所有 ACTIVE 执行后转 FROZEN；过期执行不会自动忽略 |
| start-step | FROZEN 下登记 backup/migrate/publish/rollback/verify；同一 operation 仅一个 RUNNING 步骤，request ID 不可重放 |
| finish-step | 当前 owner/epoch 核对实际结果后记录证据引用；旧步骤、旧 epoch、重复完成均拒绝 |
| reconcile | 外部结果不明时转 RECOVERY，保留阻止状态 |
| takeover | 操作者先确认旧进程已停止或隔离、外部结果已核对，再记录证据并提升 epoch；不自动开放业务 |
| complete | 最新步骤必须为当前 epoch 的成功 verify，才允许 OPEN |

用各子命令的 `--help` 查看参数。不得以“超时”“命令没返回”或“证据路径存在”替代实际隔离和结果核对。每次接续先查询状态，不能自动换 request ID 或刷新资源版本后重试。

业务账号只读环境控制表，并登记/结束业务执行；不能修改维护状态、期限或删除登记。维护账号可以更新协调表，但无业务表、MySQL 用户表、DDL 或删除审计记录权限。权限安装器先核实 0007 与四张维护表，旧版本或部分结构会在任何账号/Secret 修改之前拒绝。

`workloads.py` 只生成条件 JSON Patch：第一步验证 UID，第二步验证 resourceVersion；API 镜像和 schema initializer 一起更新。单点组件只允许 0/1 副本，API 上限 2；StatefulSet 镜像变更要求 OnDelete 策略。生成补丁不等于获得维护权，也不等于发布完成。执行器仍须接入子步骤、兼容预检、权限、实际 Pod 验证及失败核对。

2026-10-17 已用独立零副本 Deployment 实测：当前条件补丁接受，过期 resourceVersion 与重建后的旧 UID 被 Kubernetes 拒绝；未创建 Pod，测试命名空间已清理。证据位于 `.deployment-work/m4-conditional-state.json` 和 `m4-conditional-result.txt`。

备份新增 `file_platform.maintenance_backup.run_backup_step` 集成函数，须由已取得维护权并冻结环境的调用者使用。它登记 backup 步骤、保存 receipt、调用控制节点固定路径的备份工具，并核对清单及本地摘要后完成子步骤；失败保留记录并转 RECOVERY，不自动恢复访问。0007 备份工具会核实 receipt，0006 保留原路径。该函数尚未安装正式环境，定时备份自动维护入口及实际 OBS 端到端验收仍待完成，详见 ../backup/README.md。

2026-10-19：迁移父子步骤已实现并隔离测试；SWR基线双节点拉取及相同内容的正式镜像来源接线已完成，详见SWR.md。仍未完成完整发布执行器、首次启用整体验收、在途OBS与进程隔离、API跨节点部署及正式组件升级/回退。不能据单项通过宣称M4完成。

## 首次启用父流程（未用于正式迁移）

`initial_activation.run_initial_activation`仅接收真正的ActivationCollector实例。调用前必须在外部隔离旧API、Worker、Dispatcher、Cleaner及备份调度，并保持隔离；当前模块不会停业务、重启服务或开放业务。它不是可以直接执行的生产CLI。

顺序为prepare实时采集与业务OBS读回，核对DDL连接的数据库名及server_uuid，独占创建持久父intent，调用固定备份程序创建新备份，绑定实际run目录，接入OBS备份回读验证器，再调用exact0007迁移并绑定真实持锁连接。成功只返回FROZEN。已有父intent、备份失败/超时、目标实例不匹配或备份身份异常都会阻断后续迁移。失败后人工核对进程、备份和schema，不删除intent或换operation重试。

备份程序目前固定正式数据库目标，因此父模块明确拒绝隔离namespace，隔离MySQL函数测试不等于该父模块完成端到端验收。仍需可信配置/最小权限、完整隔离编排和真实联调，才能运行正式首次启用。

2026-10-20维护入口：`entry_gate.py`生成immutable ConfigMap及私有Web的UID/resourceVersion条件补丁。关闭后所有业务URL返回503（API为maintenance JSON、网页为维护提示），仅healthz返回200。开启仅移除已核对的专用挂载；不会恢复副本、解除数据库维护或自动回退。仅允许单副本Recreate、无command/args覆盖的已审查Web。Kubernetes补全的configMap.defaultMode=0644允许规范化，其他配置变化拒绝。真实隔离验证7类GET/POST/HEAD请求503、healthz200、移除后首页200及过期补丁拒绝均通过，命名空间已删除。证据`.deployment-work/m4-entry-result.txt`；正式入口未变更。

`python -m ops.deploy.initial_activation_cli audit|activate --owner <负责人>`是新增控制节点入口草稿，尚未安装。固定读取`/etc/file-platform-maintenance/initial.json`，文件及凭据必须root所有/0600、目录root所有/0700并检查父目录。`audit`只报告观测，不表示已隔离；`activate`仍由真实collector和父流程检查隔离/备份/实例后执行exact0007，只返回FROZEN。专用`filemigrate`通过本地转发连接，账号授权与转发部署尚待实现；拒绝root/业务/维护账号替代。配置指定资源绑定、context、集群/命名空间UID、三节点inventory、受限known_hosts/OBS读凭据、备份与journal目录和源release。此CLI不负责关闭入口或排空后台，不能跳过外部隔离编排直接用于正式环境。数据库连接在失败后关闭，无自动重试/开放业务。

2026-10-21 07:08：迁移账号工具`ops/iam/provision_migration.py`已修复数据库名通配符、routine/PROXY漏检以及库名排序规则比较问题；partial_revokes OFF/ON均在临时MySQL通过范围/越权拒绝和0007新增表实测，复审无确认P1/P2。尚未正式安装；不得将角色单项验证视为整个首次启用已验收。

`initial_isolation.py`新增首次外部停写编排草稿：实际collector预检、独占持久intent、停备份timer、维护入口条件挂载与HTTPS核验、暂停Cleaner、条件缩容API/dispatcher/worker、最终真实隔离复查。10项本地控制流程测试通过且已只读复审，无整套真实联调。失败无自动重试或开放业务；早期可能仅暂停备份，后期可能仍有部分writer运行，只能记录隔离未完成，核对现场后处理。正式运行前仍需提前说明维护窗口，并完成可信CLI接线与整体验证。

2026-10-24发布步骤接线：`workload_step.run_workload_step`新增必填`context`、`cluster_uid`（kube-system命名空间UID）、`namespace_uid`。这些值必须来自可信部署配置；`cluster_target.verify_target`在登记维护子步骤之前，用指定context只读核对两个UID，修改请求继续显式使用同一context。请求摘要保留目标身份；拒绝响应不完整、错误UID及目标重建。执行期间kubeconfig必须受保护，不可并发改写。此检查不能代替兼容性实测、维护权、旧进程隔离或rollout业务验收。

本次真实隔离零副本验证使用`auth-check-e2e26630`：错误集群UID在intent前拒绝、正确目标条件镜像补丁通过、旧resourceVersion拒绝且保留RECOVERY待核对；未创建业务Pod，测试命名空间删除。精确退出状态见`.deployment-work/m4-target-running.json`及`m4-target-result.txt`。完整发布/回退编排仍未交付，本轮用户限定不进入正式维护。

2026-10-25新增 `maintenance_http.probe_frozen_http(namespace)`：仅从可信集群内探针观察固定API Service的维护HTTP契约，返回 `FROZEN_HTTP_OBSERVED/business_verified=False`。禁用环境代理、重定向与重试；响应体上限4096字节，socket timeout上限10秒。调用者必须另外核对集群/namespace/Service/Endpoint所有权及FROZEN维护权，并施加总进程时限。它尚未接入正式CLI/解除维护verify。

真实隔离 `auth-check-0150e55a` 通过：既有组件阶段启动实际API双副本、Worker、Dispatcher，真实schema初始化与就绪检查通过；Service及EndpointSlice归属核对后，60秒总期限的无业务凭据客户端得到livez/readyz 200、身份GET/登录POST 503维护响应。11步骤成功、FROZEN保持、namespace删除、exit0。四次Service请求不证明分别命中两个副本，不是完整OBS业务或正式发布验收；证据 `.deployment-work/m4-http-evidence.json`。

2026-10-26：`http_step.run_http_step`已完成真实隔离验收。调用方须提供可信API snapshot、受保护的context/集群及namespace UID、资源绑定，以及仅允许http-client访问API/DNS的网络策略。它保存独占intent并登记publish步骤，前后复核Service/Endpoint与维护所有权；60秒生命周期探针拒绝未审查的DNS/主机网络/命令/凭据注入，成功保存结果并请求带UID条件删除。失败保留待核对状态，不重放、不开放；成功不是解除维护的verify。

本轮auth-check-955d8b54共12步骤SUCCEEDED、FROZEN保持、重复与complete均拒绝，namespace删除、exit0。证据`.deployment-work/m4-http-step-evidence.json`及`m4-http-step-observation.json`；修正后全量1004通过/69条件跳过。仍未完成完整首次启用CLI/备份/OBS业务/受控开放闭环，Service观察不证明请求分别命中每个API副本。

2026-10-26 HTTP受限入口：`python -m ops.deploy.http_step_cli --owner <existing-owner>`固定读取`/etc/file-platform-maintenance/http.json`。配置字段为resources、binding、operation_id、epoch、context、cluster_uid、namespace_uid、mysql、journal_directory、api_snapshot、request_id；mysql字段为host、port、database、user、password_file、server_uuid。只能使用回环转发和filemaintenance账号，server_uuid应来自已核实的安装目标。配置/密码/快照须root-owned 0600，journal为root-owned 0700，父路径不可由其他身份写入。snapshot是可信阶段产生并审查的完整API Deployment，不应临时读取当前对象后当作期望值；调用方仍须保障网络策略和kubeconfig。

该入口只调用已有FROZEN HTTP publish步骤，没有获取维护权、迁移、权限安装、备份或开放动作；也尚未合并进完整首次启用CLI。auth-check-9c42c602真实隔离以私有临时配置运行内部run入口，验证filemaintenance实际连接/UUID/路径权限和12步骤成功、重复及complete拒绝，namespace清理exit0。没有安装固定正式配置或执行正式入口。
