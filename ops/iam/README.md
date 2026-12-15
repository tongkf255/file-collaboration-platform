# M2 OBS 组件权限

数据库运行身份由provision_database.py按表授权。MySQL 8.4的FOR UPDATE除SELECT还要求UPDATE/DELETE/LOCK TABLES之一，因此API及清理器只对authorization_scopes补UPDATE(id)列授权，不授予该表其他列更新或全库锁权限。2026-10-15已用真实隔离MySQL验证文件流程和拒绝操作；2026-10-15正式M2发布已安装并启用这些受限身份，发布记录为DEPLOYED。

2026-10-24：当前M4安装器要求数据库已为0007且四张维护表齐全，并必填可信`context`、`cluster_uid`、`namespace_uid`。读取或更改Secret/数据库前核对集群与命名空间身份，所有后续kubectl命令显式使用该context；受保护kubeconfig在执行期间不得变化。预期UID应来自已核实的部署配置，不能把同一轮目标查询值直接冒充正式可信配置。

在受保护源码根目录使用`python -m ops.iam.provision_database --context <可信上下文> --cluster-uid <可信集群UID> --namespace-uid <可信命名空间UID>`；默认目标仍是正式命名空间/数据库，因此本轮禁止执行该默认命令。隔离验收另显式传入`--namespace auth-check-<8位hex> --database test_auth --pod mysql-test`。历史省略身份参数的调用已不适用，不应重放归档发布脚本。

这是底层授权安装器，不会取得或续期维护所有权、隔离旧进程、开放业务，也不会撤销已有多余授权；须由可信首次启用编排在冻结且隔离已验证时调用，并另做实际身份登录与权限拒绝检查。现有账号无受管Secret时拒绝重置密码；已有Secret保留凭据。安装失败可能留下部分账号/授权，应核对实际状态后处理，不能将异常当作未执行。

首次启用接线优先使用`ops.deploy.initial_grants.run_initial_grants`：调用方提供已取得的FROZEN所有权、bootstrap控制数据库引擎、可信目标配置与私有持久目录。新维护账号尚未建立时不能用它作为bootstrap身份。父流程核对实际0007、DATABASE()/server_uuid与资源绑定，保存intent并登记publish步骤；底层安装器在任何身份修改前核对同一个server_uuid，且每条kubectl命令前后调用所有权检查。阶段租约900秒；600秒为每条命令前后的截止检查，已发出的kubectl最多仍等待其90秒超时，不是严格600秒终止远端SQL的保证。无无限续期线程。失败保留待核对状态，重放同一请求被拒绝；不撤销已完成的CREATE USER/GRANT，也不假定超时SQL未执行。

成功返回`GRANTS_INSTALLED`/`privileges_verified=False`仅证明安装命令完成，不能作为退出维护证明。仍需专用身份登录、预期查询和越权拒绝实测；不得自动开放业务或假定历史宽权限已被回收。接管前必须确认旧kubectl/远端SQL停止或已隔离。

这些是 IAM 角色与策略授权（Version 1.1）的可审查策略；未应用前不代表已生效。若控制台显示新版身份策略，需按该页的语法转换，不混用 Action 大小写/URN。

业务桶 `example-file-platform-data`，应用对象统一位于 `m2/objects/`；不向前端发送长期云密钥。

| 身份 | 文件 | 允许 | 不授予 |
| --- | --- | --- | --- |
| API 专用用户/组 | obs-api-policy.json | 本前缀上传、读取及前缀列举 | 删除、桶配置、备份桶、IAM/集群 |
| 清理器专用用户/组 | obs-cleaner-policy.json | 本前缀读取（包含元数据检查）、列举及删除 | 上传、桶配置、备份桶、IAM/集群 |

清理器虽然只需元数据检查，OBS 获取元数据与读取对象共用 GetObject 授权，不能声称密钥完全不能读内容。云权限只能限制组件可操作的对象集合；避免删除活跃文件还必须依靠数据库状态、引用和宽限期检查。

准备专用 IAM 用户和用户组，不附加 OBS FullAccess 等更宽策略。API 可收窄现有业务专用用户的策略；清理用户不复用业务或备份密钥。清理器只使用编程访问，不需要控制台密码。密钥下载文件只保存在受保护的 `.secrets` 或 Downloads，禁止写入此目录或提交 Git。

配置后逐项执行合成对象验证：API Put/Get成功、Delete拒绝；清理 Get/Delete成功、Put拒绝；两者访问前缀外/备份桶拒绝；无凭据读取拒绝。策略有传播延迟，按实测结果决定能否上线。禁止用真实用户文件测试删除。

来源：[华为云指定文件夹授权](https://support.huaweicloud.com/perms-cfg-obs/obs_40_0044.html)、[OBS 策略授权参考](https://support.huaweicloud.com/intl/zh-cn/api-obs/obs_04_0111.html)，2026-10-14核对。
