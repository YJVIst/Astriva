# 二进制手动部署

适用 Debian 12/13、Ubuntu 22.04/24.04，amd64 或 arm64，systemd。建议至少 1 GB 内存、2 GB 可用空间；大规模节点请按负载配置。以下在全新服务器上以 root 执行。所有命令按顺序在同一终端执行，任何一步失败应先修复，不要跳过。已有实例请看文末升级；宝塔服务器请使用 [宝塔部署教程](deployment-baota.md)。

管理员登录账户为**邮箱地址**，管理员和用户使用同一登录页。二进制内嵌前端，不需要安装 Node.js 或 Rust。被控需要主控的可信 HTTPS 地址；仅 HTTP 面板可以先管理账户，配置 HTTPS 后再接入被控。

如果希望上传压缩包后直接在选定目录安装，请使用[目录部署](deployment-directory.md)；下面是逐步手动配置方式。

## 1. 下载及校验

从公开发行仓库获取安装脚本，下载并验证本机架构的发行包。

```bash
apt-get update
apt-get install -y curl ca-certificates python3 openssl postgresql postgresql-client
curl -fL https://raw.githubusercontent.com/YJVIst/Astriva/main/install.sh -o /root/install-astriva.sh
install -d -m 700 /opt/astriva-package
bash /root/install-astriva.sh --download-only /opt/astriva-package/extracted
cd /opt/astriva-package/extracted/Astriva
```

后续步骤保持在 `/opt/astriva-package/extracted/Astriva` 目录执行；重新打开终端后先切回此目录。

也可以在这里运行 `python3 deploy/install.py`，交互完成两种安装方式。以下步骤展示不使用安装器的完整配置。

## 2. 配置服务账户与 PostgreSQL

```bash
systemctl enable --now postgresql
getent passwd astriva >/dev/null || useradd --system --user-group --home-dir /var/lib/astriva --shell /usr/sbin/nologin astriva
install -d -m 700 /etc/astriva /var/lib/astriva
install -d -m 755 /usr/local/lib/astriva/releases
install -m 755 bin/astriva /usr/local/lib/astriva/astriva
cp -a releases/. /usr/local/lib/astriva/releases/
chown -R root:root /usr/local/lib/astriva
chmod -R go-w /usr/local/lib/astriva
```

以下脚本仅用于首次部署：遇到已有同名数据库或配置会停止，不会重置它们。数据库密码和数据加密密钥随机生成，写入 root 专属文件，不进入命令行参数。

```bash
python3 - <<'PY'
import os, pathlib, subprocess
os.umask(0o077)
p=pathlib.Path('/etc/astriva/astriva.env')
if p.exists(): raise SystemExit('已有配置，请按升级章节操作')
def pg(sql):
    r=subprocess.run(['runuser','-u','postgres','--','psql','-X','-At','-v','ON_ERROR_STOP=1','postgres'],input=sql,text=True,capture_output=True)
    if r.returncode: raise SystemExit(r.stderr)
    return r.stdout.strip()
if pg("SELECT count(*) FROM pg_roles WHERE rolname='astriva'")!='0' or pg("SELECT count(*) FROM pg_database WHERE datname='astriva'")!='0':
    raise SystemExit('已有同名角色或数据库，请使用已有配置或先选择其他名称')
password=os.urandom(24).hex()
key=os.urandom(32).hex()
# Save before database creation: retain recovery material if a later command fails.
p.write_text(f'DATABASE_URL=postgres://astriva:{password}@127.0.0.1:5432/astriva\nASTRIVA_ORIGIN=http://127.0.0.1:18220\nASTRIVA_LISTEN=127.0.0.1:18220\nASTRIVA_TRUST_PROXY=false\nASTRIVA_ALLOW_HTTP=false\nASTRIVA_DATA_KEY={key}\nASTRIVA_RELEASE_DIR=/usr/local/lib/astriva/releases\n')
p.chmod(0o600)
pg("CREATE ROLE astriva LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '"+password+"';")
pg('CREATE DATABASE astriva OWNER astriva;')
print('数据库已创建；连接串保存在 /etc/astriva/astriva.env')
PY
```

PostgreSQL 默认仅本机监听即可，不需要对公网开放 5432。数据库角色不应具备超级用户权限。

## 3. 初始化管理员与站点

```bash
set -a
. /etc/astriva/astriva.env
set +a
read -r -p '站点名称：' SITE_NAME
read -r -p '管理员邮箱：' ADMIN_EMAIL
read -r -s -p '管理员密码（12–128 字节）：' ADMIN_PASSWORD; echo
printf '%s\n' "$ADMIN_PASSWORD" | /usr/local/lib/astriva/astriva init-admin \
  --email "$ADMIN_EMAIL" --site-name "$SITE_NAME" --password-stdin \
  --credentials /var/lib/astriva/管理员登录信息.txt
unset ADMIN_PASSWORD
install -m 644 deploy/astriva.service /etc/systemd/system/astriva.service
systemctl daemon-reload
python3 deploy/configure-maintenance.py
systemctl enable --now astriva
for attempt in {1..30}; do curl -fsS http://127.0.0.1:18220/api/health >/dev/null 2>&1 && break; sleep 1; done
curl -fsS http://127.0.0.1:18220/api/health
```

初始化会自动运行数据库迁移；重复初始化会拒绝覆盖现有管理员。

下面的 4A 与 4B 按需选择一种；初次仅安装面板后，也可以再执行 4B 添加 HTTPS。

## 4A. 仅 Rust Web 端口

编辑 `/etc/astriva/astriva.env`，把下列值改为实际地址和端口（以下 IP 是示例，不要照抄）：

```ini
ASTRIVA_ORIGIN=http://203.0.113.10:18220
ASTRIVA_LISTEN=0.0.0.0:18220
ASTRIVA_TRUST_PROXY=false
ASTRIVA_ALLOW_HTTP=true
```

运行 `systemctl restart astriva`，放行该 TCP 端口，然后访问配置的地址。HTTP 不加密密码与会话，适合安装验证或受保护网络；公网使用请自行配置 HTTPS。不能用其他 Host/IP 作为登录地址，Origin 校验会拒绝。

自行配置反向代理后：将 `ASTRIVA_ORIGIN` 改为最终 `https://panel.example.com`，`ASTRIVA_ALLOW_HTTP=false`。本机代理时将监听改回 `127.0.0.1:18220`，设置 `ASTRIVA_TRUST_PROXY=true`，代理必须覆盖 `X-Real-IP`。跨机器代理不要直接启用受信任代理选项；使用受保护的本机转发入口，避免信任用户伪造的 IP 请求头。

## 4B. Nginx + HTTPS 与自动续签

将域名 A 记录指向服务器；如有 AAAA 记录，IPv6 也必须能到达此机。开放 TCP 80、443。Cloudflare 建议申请时使用仅 DNS，避免规则阻断 ACME。将下面脚本中的域名替换为自己的域名。

```bash
apt-get install -y nginx certbot
DOMAIN=panel.example.com
install -d -m 755 /var/lib/astriva-acme
cat > /etc/nginx/conf.d/astriva.conf <<EOF
map \$http_upgrade \$astriva_ws_connection { default upgrade; '' close; }
server {
    listen 80;
    server_name ${DOMAIN};
    location ^~ /.well-known/acme-challenge/ { root /var/lib/astriva-acme; }
    location / { return 301 https://\$host\$request_uri; }
}
EOF
nginx -t
systemctl enable --now nginx
systemctl reload nginx
certbot certonly --webroot -w /var/lib/astriva-acme --non-interactive \
  --agree-tos --register-unsafely-without-email --cert-name "astriva-${DOMAIN}" -d "$DOMAIN"
cat >> /etc/nginx/conf.d/astriva.conf <<EOF
server {
    listen 443 ssl;
    server_name ${DOMAIN};
    ssl_certificate /etc/letsencrypt/live/astriva-${DOMAIN}/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/astriva-${DOMAIN}/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    client_max_body_size 4m;
    location / {
        proxy_pass http://127.0.0.1:18220;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection \$astriva_ws_connection;
        proxy_read_timeout 90s;
    }
}
EOF
DOMAIN="$DOMAIN" python3 - <<'PY'
import os, pathlib
p=pathlib.Path('/etc/astriva/astriva.env')
v=dict(line.split('=',1) for line in p.read_text().splitlines() if line and not line.startswith('#'))
v.update(ASTRIVA_ORIGIN='https://'+os.environ['DOMAIN'], ASTRIVA_LISTEN='127.0.0.1:18220', ASTRIVA_TRUST_PROXY='true', ASTRIVA_ALLOW_HTTP='false')
p.write_text(''.join(k+'='+x+'\n' for k,x in v.items())); p.chmod(0o600)
PY
nginx -t
systemctl restart astriva
systemctl reload nginx
install -d -m 755 /etc/letsencrypt/renewal-hooks/deploy
install -m 755 deploy/certbot-reload-nginx.sh /etc/letsencrypt/renewal-hooks/deploy/astriva-nginx.sh
systemctl enable --now certbot.timer
certbot renew --cert-name "astriva-${DOMAIN}" --dry-run --no-random-sleep-on-renew
/etc/letsencrypt/renewal-hooks/deploy/astriva-nginx.sh
for attempt in {1..30}; do curl -fsS "https://${DOMAIN}/api/health" >/dev/null 2>&1 && break; sleep 1; done
curl -fsS "https://${DOMAIN}/api/health"
```

上面的检查分别验证模拟续签和 Nginx 重载钩子，兼容 Debian 12 自带的 Certbot；实际续签成功后 Certbot 会自动执行 deploy 钩子。

只修改 Astriva 自己的 Nginx 配置，不要删除服务器其他站点配置。如果已有同域名配置，应先合并，避免重复 `server_name`。80 端口须长期可达，供 HTTP-01 自动续签。IPv6 直连需按本机实际情况添加 `listen [::]:80` 和 `listen [::]:443 ssl`，或删除未提供服务的 AAAA 记录。

## 5. 接入节点

1. 登录用户页，右上角切换管理员后台。
2. 服务器管理填写名称，按需启用 BBR / FQ，生成接入命令并在节点服务器以 root 执行，无需向面板提供 SSH 凭据。
3. 创建套餐，再选择节点协议并绑定套餐。AnyTLS 填写连接地址、端口、SNI，并选择自签、ACME 或上传证书；Shadowsocks 2022 按 [节点配置说明](shadowsocks.md) 选择算法和伪装。
4. 用户获得有效套餐后可获取订阅；自签证书且要求验证时使用 sing-box/Mihomo 专用模板。

主控包不包含节点程序。节点从 [Astriva-node](https://github.com/YJVIst/Astriva-node) 下载对应架构的 Rust agent、sing-box 与 Xray；对应内核源码与许可随节点包提供。统计接口只监听节点本机，agent 通过 HTTPS/WSS 主动访问主控。

## 查看信息、备份与升级

后台支持在线检查更新和加密备份/恢复，首次手动安装上面的步骤会绑定独立维护服务；旧安装、自定义路径及被控更新请参阅 [维护说明](maintenance.md)。

一键安装信息：`cat /var/lib/astriva/安装信息.txt`。手动安装管理员信息：`cat /var/lib/astriva/管理员登录信息.txt`；数据库连接串：`cat /etc/astriva/astriva.env`，都仅 root 可读。不要把这些文件放进 GitHub 或工单。

升级前保存旧二进制、整个环境文件（尤其 `ASTRIVA_DATA_KEY`）和数据库：

```bash
install -d -m 700 /var/backups/astriva
cp -p /etc/astriva/astriva.env /var/backups/astriva/astriva.env
cp -p /usr/local/lib/astriva/astriva /var/backups/astriva/astriva.previous
runuser -u postgres -- pg_dump -Fc astriva > /var/backups/astriva/astriva.dump
chmod 600 /var/backups/astriva/*
```

下载并校验新版包后，停止服务，替换主控及 `releases/`，保留 `/etc/astriva`、PostgreSQL 数据库和环境密钥，再启动。不要重新 `init-admin`，不要更改已有迁移文件。升级失败先停止服务；二进制和数据库必须成对恢复到备份状态，不要盲目用旧版本连接已升级数据库。

```bash
systemctl stop astriva
install -m 755 bin/astriva /usr/local/lib/astriva/astriva
cp -a releases/. /usr/local/lib/astriva/releases/
systemctl start astriva
systemctl status astriva --no-pager
journalctl -u astriva -n 80 --no-pager
```

## 常见故障

- **输入时提示 UTF-8 编码错误**：使用 v0.17.2 或更新的安装包，将 SSH 终端字符编码设为 UTF-8，重新输入提示项。不要删除现有 `state.json` 或数据库；修复后的安装器不会替换密码中的字符。

- **无法下载 GitHub**：网络需能访问 github.com 和 release 资产域名；可从另一台机器下载校验后上传本机，执行包内安装器。不要关闭 TLS 校验。
- **证书失败**：检查 A/AAAA、80 端口、安全组、Cloudflare 规则；修复后重跑安装器，已保存密码和数据库不会重建。
- **登录来源校验失败**：访问地址必须和 `ASTRIVA_ORIGIN` 完全一致，包括协议及端口。
- **Secure Cookie 不生效**：HTTPS origin 必须通过 HTTPS 打开；直接 HTTP 模式须明确启用 `ASTRIVA_ALLOW_HTTP`。
- **验证码失败**：Turnstile 需填写正确 Site Key/Secret，允许本站域名；不要通过关闭后端验证解决手机问题。
- **节点离线**：检查 HTTPS 证书、出站网络和 `journalctl -u astriva-agent`；系统重装或更换机器后使用故障切换生成新接入命令。
- **无法申请证书但数据库已完成**：不要删除安装器的 `state.json`；相同命令会继续部署。


