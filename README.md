# Astriva

Astriva 是基于 Rust 和 PostgreSQL 的多用户代理管理面板。管理员可以管理套餐、订单、用户、节点和订阅。用户在网页中购买套餐、查看用量，使用第三方客户端导入订阅。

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

## 更新

在管理员后台「面板更新」检查并应用发布版本。节点在「服务器管理」中独立检查和更新。安装与更新通过 HTTPS 下载并校验发行包，支持 amd64、arm64。建议为面板保留数据库备份及主控数据加密密钥。

问题反馈可提交 GitHub Issue，或通过 Telegram 群组 @vistartu 联系。

由 Astriva 项目团队与 OpenAI Codex（AI 开发助手）协作开发。
