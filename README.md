# Astriva

Astriva 是基于 Rust 和 PostgreSQL 的多用户代理管理面板。管理员可以管理套餐、订单、用户、节点和订阅。用户在网页中购买套餐、查看用量，使用第三方客户端导入订阅。

## 在线演示

[浏览站点首页](https://demo.vistart.art/) · [进入管理员后台沙盒](https://demo.vistart.art/admin)

登录邮箱和密码均为 `admin@admin.com`。登录后进入管理后台，点击右上角「用户中心」即可查看套餐、流量和客户端订阅。被控服务器、节点、套餐及订单均为虚拟数据，示例订阅地址使用 `.invalid` 域名。沙盒允许浏览和筛选，业务更改会被拒绝。

### 站点首页

![Astriva 访客首页，展示登录入口和星球插画](docs/images/demo/landing.png)

### 用户中心

![用户中心的我的账户页，展示账户状态、套餐、流量用量和站点公告](docs/images/demo/user-center.png)

### 管理后台

![Astriva 管理后台总览，展示收入、流量、节点和 DoH 查询趋势](docs/images/demo/overview.png)

<details>
<summary>查看更多截图 · 服务器管理、套餐和订阅</summary>

### 服务器管理

![虚拟被控服务器的地区、连接状态和累计流量](docs/images/demo/servers.png)

### 用户套餐

![用户中心展示轻量计划、标准计划、进阶计划和旅行流量包](docs/images/demo/plans.png)

### 我的订阅

![虚拟套餐的授权、流量用量和客户端示例订阅地址](docs/images/demo/subscription.png)

</details>

## 面板功能

- **面板与账户** 支持邮箱验证、两步验证、管理员和客服权限、邀请返利、站点通知与工单。
- **套餐与计费** 支持周期和一次性流量套餐、优惠券、余额抵扣、设备限制、流量倍率和支付回调。
- **服务器与节点** 支持手动接入、故障切换、远程配置和更新，使用 sing-box 和 Xray 两种内核。可从节点命令行查看日志、暂停代理、恢复服务或卸载。
- **订阅与 DNS** 支持多种第三方客户端格式、订阅防火墙、访问日志、异常告警与可选的内置私有 DoH。
- **运行维护** 提供独立维护进程、更新回退、数据库备份与恢复。

## 部署

使用 Debian 12/13 或 Ubuntu 22.04/24.04，支持 amd64 和 arm64。请在新服务器的 root 终端运行：

```bash
curl -fL https://raw.githubusercontent.com/YJVIst/Astriva/main/install.sh -o install-astriva.sh
bash install-astriva.sh
```

安装菜单可选择仅面板与 PostgreSQL，或同时配置 Nginx 与 HTTPS。节点机器从后台「服务器管理」获取接入命令。

[手动部署](docs/deployment-binary.md) · [指定目录部署](docs/deployment-directory.md) · [宝塔部署](docs/deployment-baota.md) · [源码编译](https://github.com/YJVIst/unit/blob/main/docs/deployment-source.md) · [节点发布与操作命令](https://github.com/YJVIst/Astriva-node)

## 从旧版 YJunit 升级

在旧版 **主控服务器** 的 root 终端运行下面这条命令。脚本会把原实例升级到 Astriva 社区版 `v0.24.8`，以后可在管理员后台继续更新。

```bash
curl -fsSL https://raw.githubusercontent.com/YJVIst/Astriva/main/upgrade-yjunit.sh -o /root/upgrade-yjunit.sh && bash /root/upgrade-yjunit.sh
```

若想先检查能否升级，可先下载脚本并运行 `bash /root/upgrade-yjunit.sh --check`。预检会验证发行包、旧版数据库迁移记录、PostgreSQL 工具和可用空间，全程保持面板在线。正式升级会短暂停止主控，以创建一致的数据库备份。所需时间取决于数据库大小、磁盘速度和待执行的数据库迁移。

- 适用于使用 systemd 的官方 YJunit 主控，支持原通用安装、指定目录和宝塔目录安装。数据库须为面板专用的 PostgreSQL，服务与环境文件须由 root 管理。脚本会在停机前核对官方数据库迁移记录和节点协议。带额外 schema 或扩展的数据库需要单独迁移。
- 沿用原数据库、数据密钥、用户密码、套餐、订阅链接和节点绑定。原域名、端口、反向代理和证书配置继续生效。升级后用 `systemctl status astriva astriva-maintenance` 查看状态。原安装目录和系统用户会保留。
- 节点被控独立更新。如需升级被控，在新面板的「服务器管理」检查更新。
- 备份保存在脚本输出的 `legacy-backup-*` 目录，仅 root 可读。确切路径也记录在 `/var/lib/astriva-legacy-upgrade/current.json`。备份包含数据库和密钥，应按敏感数据保存。
- 停机后、开放新版监听端口前发生错误时，脚本会尝试自动回退。若运行被中断，重新执行同一脚本会按已记录的阶段恢复。若结果提示已恢复旧服务，可再次运行脚本开始新一轮升级。若新面板已对外提供服务，脚本会优先继续完成切换，保护已写入的新数据。

确需恢复升级前快照时，在原主控运行以下命令。此操作会丢弃快照之后的新增订单、流量和其他写入。已通过后台再次升级的实例，应使用对应版本的备份恢复。

```bash
bash /root/upgrade-yjunit.sh --rollback --discard-new-writes
```

## 更新

在管理员后台「面板更新」检查并应用发布版本。节点在「服务器管理」中独立检查和更新。安装与更新通过 HTTPS 下载并校验发行包，支持 amd64、arm64。建议为面板保留数据库备份及主控数据加密密钥。

问题反馈可提交 GitHub Issue，或通过 Telegram 群组 @vistartu 联系。

由 Astriva 项目团队与 OpenAI Codex（AI 开发助手）协作开发。
