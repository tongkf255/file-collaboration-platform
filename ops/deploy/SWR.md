# SWR 镜像与拉取凭据

2026-10-19现场验证。华北-北京四，组织`file-platform`，仓库`api`、`web`。固定镜像引用和Secret名称见`swr-baseline.json`，该文件不包含凭据。

## 已验证边界

- 原M3两份镜像上传后，独立读取远端manifest并核对SHA256摘要。
- 专用IAM编程访问用户`file-platform-pull`由用户在组织中授予“读取”。长期认证实际读两份manifest成功；匿名读两份均拒绝。
- 两计算节点分别运行API与web测试Pod，`imagePullPolicy: Always`且按digest引用，四个Pod均Succeeded、运行时imageID与指定摘要相同。
- 临时命名空间`swr-check-352f5ac9`已删除；正式`file-platform`命名空间已创建`kubernetes.io/dockerconfigjson`类型Secret `swr-pull`。
- 上午拉取验收时凭据尚未引用到正式工作负载，测试没有连接业务服务。下午重启恢复后状态见下文。

本轮没有尝试写入或删除镜像，不能以读取成功代替写权限拒绝测试。组织授权来自用户确认；不能把测试扩大为完整IAM策略审计。

## 重启后的凭据校验恢复

2026-10-19 16:04三节点重启后，原localhost标签仍存在于ctr/CRI，但旧Never策略工作负载报ErrImageNeverPull。Kubernetes在凭据校验不通过时也使用该错误，不能直接认定镜像文件丢失。上午通过SWR凭据拉取同一image ID后，不能再假定旧本地别名可无凭据运行。

本次恢复通过UID/resourceVersion条件补丁，将现有API、Worker、Dispatcher、Web和Cleaner的应用镜像及API初始化镜像改为`swr-baseline.json`中同内容digest，策略IfNotPresent、引用swr-pull。未运行迁移、未执行旧发布脚本、未更换业务二进制。16:15完整恢复检查通过，包括新Cleaner成功、0006结构、私有HTTPS、数据依赖和备份调度。

证据见`.deployment-work/swr-source-recovery-result.json`及`recovery-20261019T081514365571Z.json`。后续重启验收须覆盖凭据引用和实际可启动性，不能只检查ctr镜像列表。参考[Kubernetes错误语义与凭据校验](https://github.com/kubernetes/kubernetes/blob/v1.36.0/pkg/kubelet/images/image_manager.go)。

## 使用与接续

`backend/deploy/render.py`和`render_jobs.py`接受`image_pull_secret`参数；受控发布时传入`swr-pull`并使用远端digest引用。渲染器的维护开关属于M4候选，不能把M3基线镜像直接套入M4清单执行。

该基线仅证明0006阶段可用。未来升级0007之后是否允许回退须经过兼容性预检和维护流程；本文件不授权直接回退旧业务程序。

密钥CSV仅存放`.secrets/swr/pull-access-key.csv`，已被Git忽略且继承受限ACL。不要输出CSV、Docker认证JSON或Kubernetes Secret。长期凭据按华为云规定由AK/SK计算；禁用/删除对应AK或撤销组织读取授权会影响后续拉取，故更换凭据需先做隔离拉取验证，再按resourceVersion更新Secret。不要直接重跑创建脚本覆盖现有Secret。

现场证据：`.deployment-work/m4-swr-baseline-result.json`、`m4-swr-pull-permissions.json`、`m4-swr-pull-result.json`。临时上传认证与长期只读凭据分开，不将临时登录命令用于正式长期拉取。

参考：[SWR镜像授权](https://support.huaweicloud.com/usermanual-swr/swr_01_0015.html)、[长期登录凭据](https://support.huaweicloud.com/usermanual-swr/swr_01_1000.html)。
