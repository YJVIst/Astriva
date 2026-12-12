# 上传压缩包后在指定目录安装

适用于 v0.10.2 起，Debian 12/13、Ubuntu 22.04/24.04，amd64/arm64、root、systemd。宝塔用户请直接使用[宝塔教程](deployment-baota.md)，避免安装第二套数据库或 Nginx。

## 下载与安装

从 [Releases](https://github.com/YJVIst/Astriva/releases) 下载对应架构二进制包和 `SHA256SUMS`。以下以 `/opt/astriva` 和 amd64 为例，安装目录可替换成自己的持久目录：

```bash
mkdir -p /opt/astriva
cd /opt/astriva
# 将压缩包和 SHA256SUMS 上传到这个目录后执行：
sha256sum --ignore-missing -c SHA256SUMS
tar -xzf astriva-community-v0.24.15-linux-amd64.tar.gz
bash Astriva/install-local.sh --directory /opt/astriva
```

请先确认校验结果为 OK，再执行安装命令。ARM64 使用 `linux-arm64` 压缩包。

如果使用源码归档，从源码根目录运行同一脚本即可下载并校验对应版本。

菜单支持：

1. **仅面板**：输入站点名称、管理员邮箱、密码及访问端口，自动创建独立 PostgreSQL 用户和数据库；之后自行配置 HTTPS 代理。
2. **面板 + Nginx + HTTPS**：输入站点名称、管理员邮箱、密码和已经解析到本机的域名；配置数据库、Nginx、证书及自动续签。

脚本先检测已安装组件，复用已有 PostgreSQL，只有缺失组件才通过 apt 安装。已有 `astriva` 数据库时，为新安装生成其他独立名称，绝不覆盖已有业务数据库。已有主控实例必须显式迁移。完整 HTTPS 模式需要域名解析正确，80/443 对外可达；同域名已有手工 Nginx 站点时请先整理配置，安装器不会覆盖非本项目管理的文件。

## 文件与登录信息

安装完成终端显示访问地址、管理员账号密码及数据库连接信息，也保存为：

```bash
cat /opt/astriva/.astriva/安装信息.txt
```

程序、节点组件、配置、数据库客户端及维护数据在 `/opt/astriva/.astriva` 中。它由 root 所有、权限 700，Rust 服务只通过 systemd 的只读挂载读取程序和节点组件。网页进程不能读取这个目录中的密码文件。systemd 单元和 root 维护程序仍会注册到系统目录。

上级目录必须 root 所有且不能被其他用户写入；支持中文和空格，不支持软链接、引号、控制字符、冒号或百分号路径。不要放在 `/tmp`、会被清理的临时目录或普通用户可修改的上级目录。重复运行同一安装命令不会重置已完成安装的密码或数据库。

## 检查

```bash
systemctl is-active astriva astriva-maintenance
curl -fsS http://127.0.0.1:18220/api/health
```

如果修改了端口，替换第二条命令的端口。后台更新、加密备份和恢复均使用实际安装路径；使用界面更新，不要将新压缩包直接覆盖 `.astriva`。

只安装面板时，请先配置自己的可信 HTTPS 入口，再接入节点。完整 HTTPS 模式可执行 `systemctl status certbot.timer` 检查续签定时器。

## 迁移已有安装

在后台导出备份并离线保存，然后在新目录执行：

```bash
bash Astriva/install-local.sh --directory /opt/astriva --migrate-existing
```

沿用原数据库、账号、密钥和端口，不重新创建管理员。保存一致性数据库快照，复制维护文件，逐表校验后短暂停机切换服务，失败自动回退。旧二进制及环境文件保留，迁移快照存入新目录 `.astriva/migration-backup`，校验结果为 `.astriva/迁移核验.json`。已有运行站点的 Nginx 和 HTTPS 配置保持原设置。

日志在 `.astriva/install.log`，可结合 `journalctl -u astriva -u astriva-maintenance` 排错。不要删除 `.astriva` 或安装状态来处理失败。备份包含密钥和业务数据，必须只允许 root 读取。
