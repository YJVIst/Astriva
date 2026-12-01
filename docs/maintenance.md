# 面板更新、加密备份与被控更新

从 v0.8.0 起，管理员后台提供「面板更新」「数据恢复」，服务器卡片提供「检查更新」。HTTP 端口、Nginx HTTPS、手动二进制和源码构建后安装到 systemd 的部署使用同一维护机制。更新保留域名、端口、代理、数据库连接和业务配置；不覆盖其他服务。源码部署在线更新会切换为官方发布的静态二进制；需要保留自定义补丁时，应自行构建和手动升级。

v0.10.2 的目录安装器会自动绑定 `<安装目录>/.astriva` 中的程序、配置、PostgreSQL 客户端和维护数据，无需再次执行默认路径的维护配置命令。迁移后查看 `/etc/astriva/maintenance.json` 可确认实际路径。

## 安装与旧版接入

新安装器、手动部署教程和节点安装器自动配置独立维护服务。未启用维护服务的旧版主控须先按升级教程安装 v0.8.0 或更新版本的二进制及配套脚本，然后在已校验发布包目录执行（root）：

```bash
apt-get install -y python3 postgresql-client
python3 deploy/configure-maintenance.py
systemctl restart astriva
systemctl status astriva-maintenance --no-pager
```

自定义部署明确绑定实际路径，数据库须为专用非超级用户，版本匹配的 `pg_dump`、`pg_restore`、`psql` 须在 PATH 中：

```bash
python3 deploy/configure-maintenance.py \
  --binary /opt/my-panel/astriva \
  --env /etc/my-panel/panel.env \
  --releases /opt/my-panel/releases \
  --service my-panel.service \
  --data /var/lib/my-panel-maintenance \
  --socket /run/my-panel-maintenance/control.sock
systemctl restart my-panel
```

配置文件使用 `KEY=value` 格式，必须包含 DATABASE_URL、64 位十六进制 ASTRIVA_DATA_KEY、ASTRIVA_LISTEN。程序、配置和维护目录及其父目录必须由 root 拥有且不可被普通用户写入。Python 需要 3.9+。更改维护数据目录时，通过 `--data` 指定实际路径。

服务为 `/etc/systemd/system/astriva-maintenance.service`，root 专属配置 `/etc/astriva/maintenance.json`，默认数据 `/var/lib/astriva-maintenance`。Web 进程仍以低权限账户运行，仅通过组隔离的 Unix socket 请求固定维护动作，不使用免密 sudo 或任意命令接口。源码手工 `cargo run`、非 systemd 容器暂不属于自动更新支持范围，应先按手动部署教程绑定 systemd。

## 更新

1. 点击检查更新，从固定 `YJVIst/Astriva` GitHub 正式发布渠道读取版本。
2. 输入当前管理员密码确认。下载对应架构，核对 GitHub SHA256 digest、SHA256SUMS、包内文件清单和二进制版本。
3. 停止主控后创建一致性数据库/环境/程序回退快照，替换二进制与节点分发文件，执行迁移并检查健康状态。
4. 失败会尝试恢复操作前数据库、环境和程序。任务进度在数据库之外保存；页面短暂断开后会继续查询。

不支持降级。更新和恢复期间存在短暂停机，安排在低峰期。若操作系统被关机，维护服务重新启动时会恢复未完成任务；若数据库本身不可访问或磁盘故障，可能需要人工使用保留的回退快照修复。回退快照不能替代另行保存的备份。

## 导出与恢复

导出需当前管理员密码和单独的 12–128 字节备份密码。`.yjb` 使用 Argon2id 派生密钥和分块 AES-256-GCM，加密内含 PostgreSQL public schema、业务配置、证书、密钥及环境参数；没有备份密码无法恢复。数据库是一个一致性快照，导出不停止主控。备份不含系统 PostgreSQL 用户、Nginx、系统 HTTPS 证书和远端节点磁盘，迁移新主机须先按部署教程建立这些基础设施。

恢复上传上限 2 GiB，分块重试；校验密码、完整性、版本、归档路径和数据库格式后才停主控。恢复覆盖业务数据库，使用备份的数据加密密钥，同时保留目标服务器当前数据库连接、域名和监听地址。恢复后所有浏览器会话、旧安装票据、邮箱变更请求失效，旧待发邮件和旧被控更新任务取消。重新登录使用备份中的管理员账户。不要恢复来自不可信来源的数据库文件。

恢复较新版本备份被拒绝；较旧备份由现版本正常迁移。原运行状态的回退快照保存在维护目录 `rollback/`，失败快照保留；成功快照至少保留最近三份，七天后可清理更旧的成功快照。导出的加密备份由管理员下载后自行保管和删除。暂存上传/工作目录在无维护任务时清理超过一天的文件。维护日志仅 root 可读，路径 `maintenance.log`。

数据库恢复会回到备份时刻，包括流量计数；恢复后节点将同步备份中的授权。节点流量游标依赖现有计量日志，灾难恢复期间不要手工清空节点流量日志；在生产恢复前另存当前状态并安排维护窗口。

## 被控更新

服务器的「检查更新」仅比较发布清单中的 agent 与 sing-box 内核版本；仅面板版本变化不会提示被控升级。服务器管理中的「一键更新全部服务器」在验证当前管理员密码后，使用同一份发布清单检查全部服务器，并为需要升级的服务器建立更新任务。每个批次最多同时下发 3 台，关闭窗口或重启主控不会丢失任务与结果。

已是最新、已停用、更新服务离线、正在安装或更新、版本信息缺失、不兼容以及需要降级的服务器会跳过，窗口显示原因。失败任务记录具体结果，可修复原因后重新检查；已领取任务的服务器失联时保留任务，等待其恢复并上报，不强行重复下发。更新期间对应节点会短暂重启。

新节点自动安装 `astriva-agent-updater.service`。旧节点可在服务器管理重新安装一次以启用；也可上传本版本两个维护脚本后在节点运行：

```bash
python3 configure-maintenance.py --role agent
systemctl status astriva-agent-updater --no-pager
```

此命令复用 `/etc/astriva-agent/config.json`，不旋转节点令牌。每台节点独立通过现有令牌、可信 HTTPS 轮询更新任务，主控不下发任意下载 URL。管理员确认后才开始更新。校验与备份完成后切换 agent 和配套内核，等待心跳、版本、配置同步和运行状态；失败回退二进制。保留配置和 agent 的持久流量日志，不回退计量日志，避免重复计算。节点需能访问 GitHub 及发布资产域名；网络不通时保持现有转发运行。

## 时区

界面、日期输入、邮件时间和按日/月统计默认 `Asia/Hong_Kong`（HKT，UTC+8），不随浏览器所在地变化。PostgreSQL 时间戳仍保存 UTC，避免跨时区计算错误；不修改宿主机的全局时区。

## 宝塔 PostgreSQL

宝塔部署请使用[专用教程](https://github.com/YJVIst/Astriva/blob/main/docs/deployment-baota.md)。维护服务可通过 `configure-maintenance.py --pg-client-dir /usr/local/lib/astriva-pgclient` 使用 root 所有的匹配版本客户端。每次导出/更新/恢复前会检查工具主版本；禁止将更新 PostgreSQL 主版本的备份恢复到旧版本数据库。
