# M4 备份读取身份准备

2026-10-26用户选择先创建独立读取身份，再继续归档恢复。浏览器由用户操作。本文件及策略是准备材料，尚未证明云端配置完成。

沿用项目现有IAM策略语法Version 1.1：`obs-backup-reader-policy.json`只允许GetObject读取备份桶的mysql/前缀。恢复程序已知对象完整路径，不需要ListBucket/ListAllMyBuckets；没有Put/Delete/ACL/桶管理/IAM权限。策略不包含密钥。

建议创建新用户`file-platform-backup-reader`、新用户组`file-platform-backup-readers`、自定义策略`FilePlatformBackupReadOnly`；用户只加入该专用组，组只授予本策略。OBS在传统IAM中按全局服务授权。使用编程访问/访问密钥，不启用不需要的控制台访问。不要在现有writer用户下仅创建第二个AK，不给新用户附加FullAccess或其他宽权限。

下载密钥CSV到用户本机Downloads，可命名`credentials-backup-reader.csv`。不要粘贴AK/SK到聊天或写入此目录。另保留非秘密身份事实：新用户名称/用户ID、所属组、完整授权列表；这些用于判断是否与writer为不同IAM主体。若控制台只有新版“身份策略”而不接受Version 1.1，请先按实际页面确认语法，不混用两种策略格式。

用户完成后，助手核对CSV与主体信息，准备root-owned/0600独立读取凭据文件；不得覆盖writer凭据。当前initial.json backup_credentials实际与writer相同，尚未调整。安装读取凭据和配置时仅更改该明确字段，保留现有配置及旧值供接续追溯。

验收需区分：不同AK、不同IAM主体、有效权限范围、真实Get请求成功各有独立证据。读取固定已知备份清单与dump并核对摘要；对专用合成测试对象验证Put/Delete被拒绝，并验证业务桶/前缀外读取拒绝。禁止对真实备份执行删除试验，错误码应明确为权限拒绝，不能把网络错误/404当作拒绝授权证明。通过后才继续隔离归档恢复；不开放正式业务，不启动正式维护。

官方依据（2026-10-26核对）：

- [OBS指定文件夹授权](https://support.huaweicloud.com/perms-cfg-obs/obs_40_0044.html)
- [OBS策略授权项](https://support.huaweicloud.com/api-obs/obs_04_0111.html)
- [IAM用户组授权](https://support.huaweicloud.com/intl/zh-cn/usermanual-iam/iam_03_0001.html)

2026-10-26 15:32实测补记：用户已下载credentials-backup-reader.csv，导出用户名与writer不同、AK不同。真实Get备份清单/dump成功且摘要一致，合成对象Put/Delete、业务桶Get、备份前缀外Get均403/AccessDenied；证据`.deployment-work/backup-reader-verification-20261026.json`。本轮未云端查询IAM主体ID及完整策略列表。节点SSH连接失败，独立凭据文件和initial.json尚未部署；节点恢复后使用现有CSV继续，不重新创建密钥。

2026-10-26 15:35节点恢复后，backup-reader.json已安装为控制节点root:root/0600并接入initial.json的backup_credentials字段，旧配置已留存；远端读回校验通过。随后归档恢复成功，结果见m4-archive-restore-evidence.json。不同用户CSV与权限拒绝证据继续分别保留，不扩大为完整IAM策略审计。
