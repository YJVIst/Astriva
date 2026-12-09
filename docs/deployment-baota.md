# 宝塔：在网站目录部署 Astriva

适用于 v0.10.2 起的 amd64/arm64 二进制包，Debian 12/13、Ubuntu 22.04/24.04、systemd 和 root 终端。宝塔负责 Nginx、域名与证书；Rust 程序内置网页，不需要 PHP、Node.js 或 Rust 编译环境。

## 1. 创建网站与数据库

1. 宝塔软件商店安装并启动 Nginx、PostgreSQL/PgSQL。已经安装则直接复用，不运行通用安装器。
2. 将域名 A 记录解析到服务器；只有 IPv6 可用才设置 AAAA。开放 80、443，保留 SSH、宝塔管理端口；数据库和 Rust 内部端口不需要开放公网。
3. 网站 → 添加站点，填写域名，选择纯静态，数据库先不创建。已有站点直接使用。示例网站目录为 `/www/wwwroot/panel.example.com`。
4. 数据库 → PgSQL → 添加数据库，创建专供本项目的空数据库及同名用户，例如 `astriva`，保存密码。不要使用 postgres、其他项目数据库或超级用户。
5. 确保 PostgreSQL 对该用户使用密码认证，不能使用 `trust`。安装器会实际用错误密码验证，发现免密连接会停止，不会覆盖其他业务的认证规则。修复方法见下方排错。
6. 网站 → SSL，申请域名证书，启用强制 HTTPS 和自动续签。安装器从网站配置识别域名及 HTTP/HTTPS；未识别到域名时会提示输入。

## 2. 上传并解压

从 [Releases](https://github.com/YJVIst/Astriva/releases) 下载与 CPU 匹配的 `astriva-community-v0.24.14-linux-amd64.tar.gz` 或 `astriva-community-v0.24.14-linux-arm64.tar.gz`，同时下载 `SHA256SUMS`。

宝塔“文件”打开网站目录，上传安装包与校验文件。在 root 终端进入该目录，例如：

```bash
cd /www/wwwroot/panel.example.com
sha256sum --ignore-missing -c SHA256SUMS
```

确认对应安装包为 `OK` 后，在宝塔中解压，得到 `Astriva` 文件夹。也可在终端运行（ARM64 更换文件名）：

```bash
tar -xzf astriva-community-v0.24.14-linux-amd64.tar.gz
bash Astriva/install-baota.sh --directory /www/wwwroot/panel.example.com
```

`--directory` 指定实际部署目录；不填写则使用脚本所在的解压目录。路径有空格时使用双引号包围完整路径。所选目录的上级目录必须由 root 所有且不能被其他用户写入；安装器只接管所选目录，不递归修改其他网站文件。

也支持上传同版本源码包：解压后执行其中的 `install-baota.sh`，脚本自动下载并校验该版本的官方二进制，需要服务器能连接 GitHub，不会现场编译。离线环境请使用完整二进制包。

## 3. 填写安装信息

按提示输入站点名称、管理员邮箱、管理员密码及确认密码，然后输入 PostgreSQL 连接地址、端口、数据库名、用户名、数据库密码。管理员密码至少 12 字节，输入时不回显。

本机 PostgreSQL 通常填写 `127.0.0.1` 和 `5432`；以宝塔实际配置为准。数据库 TLS 模式本机可用 `prefer`，远程数据库建议 `verify-full` 并预先配置受信任 CA。客户端默认取自 `/www/server/pgsql`；不同安装位置可追加 `--pg-root /实际的/PostgreSQL目录`，其中须包含 `bin/psql`、`bin/pg_dump`、`bin/pg_restore`。

安装完成会显示访问地址、管理员信息、数据库信息，并保存到：

```bash
cat /www/wwwroot/panel.example.com/.astriva/安装信息.txt
```

`.astriva` 为 root 专属目录，权限 700，保存程序、环境配置、数据库客户端及维护数据。不要改为 www 所有，不要开放其读取权限，不要删除该目录。密码文件仅记录安装时的初始密码，面板改密后不会自动同步。

## 4. 粘贴宝塔伪静态

1. 打开网站目录中的 **宝塔伪静态.conf**，复制全部内容。
2. 宝塔 → 网站 → 设置 → 伪静态，粘贴并保存。
3. 无需另建“反向代理”项目。该片段会把请求转发给本机 Rust 服务，并保留证书验证路径。
4. 如果此站点已有旧 Astriva 反向代理配置，先备份配置，删除旧的 `location ^~ /` 和重复的 ACME location，再粘贴新片段，避免同名 location 冲突。保留宝塔 SSL、证书和其他管理配置。
5. 打开 `https://panel.example.com/login`，使用安装时的管理员邮箱及密码登录，右上角切换管理后台。

## 5. 验证与维护

```bash
systemctl is-active astriva astriva-maintenance
curl -fsS http://127.0.0.1:18220/api/health
nginx -t
```

两项服务应为 `active`，健康接口应返回 `status: ok`，Nginx 配置检查应成功。HTTPS 证书继续由宝塔续签。

后台“面板更新”和“数据恢复”仍然可用；更新器使用安装目录中实际的程序、环境文件和维护目录。操作系统的 systemd 服务及维护程序仍安装到系统目录，不要直接拖动已安装文件夹；迁移应使用下面的命令。

## 6. 将旧安装迁到网站目录

先在后台导出加密备份并下载到另一台设备。新安装包解压后执行：

```bash
bash Astriva/install-baota.sh --directory /www/wwwroot/panel.example.com --migrate-existing
```

迁移不要求重填管理员或数据库密码，不重新初始化数据库，保留原用户、订阅、节点凭据、配置和加密密钥。短暂停止面板后保存数据库快照、逐表计算内容校验值，复制维护数据并切换服务。启动前必须通过逐表一致性检查；切换失败自动恢复旧服务及快照。原程序和原配置保留。

迁移记录位于 `.astriva/迁移核验.json`，快照位于 `.astriva/migration-backup`。这些内容不能公开下载。确认域名访问与数据正确后仍建议保留备份；不要在生产数据继续变化后直接导入旧快照。

迁移完成按第 4 步替换旧代理配置。正常重跑安装命令只检查现有服务并显示安装信息，不会重置密码或清空数据库。已有迁移快照时不会覆盖快照强行重试，应先查看日志和旧服务状态。

## 常见问题

- **错误密码仍可连接**：请在宝塔数据库配置中备份 `pg_hba.conf`，在已有通用规则之前为此专用数据库及用户添加 `host astriva astriva 127.0.0.1/32 scram-sha-256`（名称按实际替换），IPv6 本机连接另加 `host astriva astriva ::1/128 scram-sha-256`。由数据库管理员以 SCRAM 方式重新设置该用户密码后重载配置。不要删除其他数据库的认证规则。远程连接使用对应来源网段及 TLS 规则。
- **数据库非空**：首次安装不会覆盖已有数据。迁移已有主控使用 `--migrate-existing`；另建新实例使用专属空库。
- **502**：检查两项服务及健康接口，确认伪静态中的端口与 `.astriva/astriva.env` 的监听端口一致。
- **CSS/JS 404**：完整粘贴生成的片段，保留 `location ^~ /`，防止宝塔静态资源规则截走程序请求。
- **重复 location**：站点还有旧代理规则，备份后只移除旧 Astriva 的重复规则，再运行 `nginx -t`。
- **安装中断**：查看 `.astriva/install.log`、`journalctl -u astriva -n 80`、`journalctl -u astriva-maintenance -n 80`，修复原因后重跑相同命令。日志可能含私有配置，分享前务必脱敏，不要删除状态文件重新初始化。
