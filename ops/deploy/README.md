# 部署与恢复固化（M4 第一批）

`check.py` 是只读恢复检查入口，`inventory.py` 在控制节点内存中执行，不落远端脚本、不迁移、不发布、不创建本机隧道。当前判定基线明确固定为已交付 M3；后续正式版本变更必须同步审核此基线，不能忽略版本漂移。

本机 Python 需要 Paramiko（本次现场使用 5.0.0）；远端使用系统 Python 标准库。连接密码仅从进程环境 `FP_SSH_PASSWORD` 读取。主机清单 JSON 的键为 `control`、`compute01`、`compute02`，值为实际连接主机；清单、公钥信任文件均放 `.secrets`，不得提交。

```powershell
backend/.venv/Scripts/python.exe ops/deploy/check.py --inventory .secrets/deploy/hosts.json --known-hosts .secrets/deploy/known_hosts --certificate .secrets/private-access/localhost.crt --output-dir .deployment-work
backend/.venv/Scripts/python.exe -m pytest ops/deploy/test_inventory.py -q
```

凭据由已授权安全入口临时传入，不写入此文档或命令示例。现有本机 Paramiko 在 TEMP/codex-ssh-audit，可在当前进程临时加入 PYTHONPATH；不修改系统级环境。

工具拒绝未知或变化的主机公钥，不使用 AutoAddPolicy。首次主机公钥需要经可信来源核验后在本地固定；固定历史首次观察值只能防止后续变化，不能追溯证明首次连接无中间人。密钥变化时核对云端身份后人工维护信任文件，不自动重新扫描并接受。

检查包括三节点启动时间、运行秒数和 boot_id、节点 Ready、系统 Pod、业务副本和镜像、PVC、0006/27表、发布状态、最近24小时备份成功记录、readyz、schema 检查、云端转发/备份timer、最近15分钟清理成功、正常证书校验下 HTTPS。历史失败清理 Pod 不代替最近成功时间。

每次保存带 UTC 时间戳的启动前记录、启动结果、完整恢复报告；连接失败返回非零并保留失败证据。报告不读取 Secret 或导出用户数据。备份检查仅核对控制节点成功清单，不重新下载 OBS 或执行恢复；它不能替代已有的远端校验/恢复证据，也不保证业务文件已备份。

M4 后续范围、顺序和验收边界见 `docs/M4-实施计划.md`。此工具不提供发布协调锁、Ansible 部署、SWR 推送或回退；这些尚未完成。

## 主机基线审计

`host-baseline.yml` 核对swap、IPv4转发、containerd/kubelet启动与运行、时间同步、版本和软件包锁定；只读命令显式在check模式执行，所有命令changed_when=false。2026-10-16已用ansible-core 2.20.10执行三节点语法/真实check验证，每节点ok=9、changed=0、failed=0。依赖锁定在ansible-requirements.txt，控制节点独立环境为/opt/file-platform/ansible-tools，不影响业务Python。

在Linux控制端准备私有Ansible inventory后运行 `ansible-playbook -i <私有清单> host-baseline.yml --check`。连接必须启用主机公钥校验，密码仅通过进程环境和env lookup传入，不写清单。此playbook仅审计，尚不负责修复配置或初始化新节点。SSH密码机制采用官方文档所述ssh_askpass，核对资料：https://docs.ansible.com/projects/ansible/latest/collections/ansible/builtin/ssh_connection.html 。

离线发布兼容检查见RELEASE.md；维护协调方案见docs/M4-维护协调设计.md，本地实现中，尚未发布或完成整体验收。


## M4 控制源码包与Ansible暂存

新增package_controller.py和ansible/stage-controller.yml。源码包与API镜像归档身份分开登记；暂存仅复制并核验内容，不安装或启动服务。2026-11-01在控制节点独立/root/ansible-check-*目录实测语法、首次执行、重复执行和check均exit0，重复/check changed=0，测试目录已删除。正式阶段前置与执行顺序见docs/M4-正式发布准备.md；尚未完成正式执行环境、固定配置和M4备份服务安装，不以暂存通过代替正式发布准备完成。
