#!/usr/bin/env python3
"""Root installer for Debian 12/13 and Ubuntu 22.04/24.04, systemd only.
No shell evaluation of user input. Passwords are passed via stdin/environment.
State permits resuming after ACME/network failures without replacing credentials.
"""
import argparse
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import termios
import time
import urllib.request

BASE = Path('/var/lib/astriva/installer')
STATE = BASE / 'state.json'
ENV = Path('/etc/astriva/astriva.env')
INFO = Path('/var/lib/astriva/安装信息.txt')
BIN = Path('/usr/local/lib/astriva/astriva')
LOG = None


def run_process(argv, *, input=None, env=None, **kwargs):
    # External package/system tools can emit arbitrary bytes, even in a UTF-8
    # locale. Decode diagnostics without hiding failed exit codes or modifying
    # input passwords/SQL. PostgreSQL data is explicitly requested as UTF-8.
    if isinstance(input, str):
        input = input.encode('utf-8')
    child_env = {**(os.environ if env is None else env),
                 'LC_ALL': 'C', 'PGCLIENTENCODING': 'UTF8'}
    result = subprocess.run(argv, input=input, env=child_env, **kwargs)
    for name in ('stdout', 'stderr'):
        value = getattr(result, name)
        if isinstance(value, bytes):
            setattr(result, name, value.decode('utf-8', errors='backslashreplace'))
    return result


def read_utf8(path):
    # Configuration and credentials must never be silently repaired/replaced.
    try:
        return Path(path).read_text(encoding='utf-8-sig')
    except UnicodeDecodeError:
        raise RuntimeError(f'文件不是有效的 UTF-8：{path}；请转换为 UTF-8 后重试，原文件未改写') from None


def run(argv, *, data=None, env=None, check=True, cwd=None):
    result = run_process(argv, input=data, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, env=env, cwd=cwd)
    if LOG:
        # Never log stdin/environment, which can contain database/admin passwords.
        LOG.write(result.stdout)
        LOG.write(result.stderr)
        LOG.flush()
    if check and result.returncode:
        raise RuntimeError(f'{Path(argv[0]).name} 执行失败，详见安装日志')
    return result


def atomic(path, text, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.next')
    with open(tmp, 'w', encoding='utf-8') as f:
        os.fchmod(f.fileno(), mode)
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def save(state):
    atomic(STATE, json.dumps(state, ensure_ascii=False, indent=2) + '\n')


def prompt(label, default='', secret=False):
    try:
        # Read one byte line before decoding: a malformed pasted character must
        # not terminate installation or be silently changed inside a password.
        with open('/dev/tty', 'rb', buffering=0) as reader, open('/dev/tty', 'w', encoding='utf-8') as writer:
            while True:
                original = None
                try:
                    if secret:
                        original = termios.tcgetattr(reader.fileno())
                        hidden = original[:]
                        hidden[3] &= ~(termios.ECHO | termios.ECHONL)
                        termios.tcsetattr(reader.fileno(), termios.TCSADRAIN, hidden)
                    writer.write(label + (f' [{default}]' if default and not secret else '') + '：')
                    writer.flush()
                    raw = reader.readline(4097)
                    too_long = len(raw) > 4096
                    while raw and not raw.endswith(b'\n') and len(raw) == 4097:
                        raw = reader.readline(4097)
                        too_long = True
                finally:
                    if original is not None:
                        termios.tcsetattr(reader.fileno(), termios.TCSADRAIN, original)
                        writer.write('\n')
                        writer.flush()
                if not raw:
                    raise RuntimeError('输入已结束')
                if too_long:
                    writer.write('输入过长，请重新输入。\n')
                    continue
                try:
                    value = raw.decode('utf-8').rstrip('\r\n')
                except UnicodeDecodeError:
                    writer.write('输入编码无效，请将 SSH 终端字符编码设为 UTF-8，再重新输入本项；尚未保存本次输入。\n')
                    continue
                return value if secret else value.strip() or default
    except termios.error:
        raise RuntimeError('无法安全关闭或恢复终端回显；请检查终端，或使用 --password-file') from None
    except OSError:
        raise RuntimeError('没有交互终端；请按部署文档使用 --mode 等参数和 --password-file') from None


def public_ip():
    # Address detection only. No API keys or deployment data sent to these endpoints.
    for endpoint in ('https://api.ipify.org', 'https://ifconfig.me/ip'):
        try:
            value = urllib.request.urlopen(endpoint, timeout=5).read(128).decode().strip()
            return str(ipaddress.ip_address(value))
        except Exception:
            pass
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(('1.1.1.1', 53))
        return sock.getsockname()[0]
    finally:
        sock.close()


def settings(args):
    if STATE.exists():
        state = json.loads(read_utf8(STATE))
        if args.mode and args.mode != state['mode']:
            raise RuntimeError('已有安装模式不同；请按文档调整反向代理，不自动覆盖已有部署')
        return state
    if ENV.exists() or BIN.exists():
        raise RuntimeError('检测到已有非本安装器管理的 Astriva；请按手动升级文档操作')
    mode = args.mode
    if not mode:
        print('1. 仅安装 Rust 面板 + PostgreSQL（自行配置反向代理）\n2. 安装面板 + PostgreSQL + Nginx + HTTPS（自动续签）')
        choice = prompt('请选择', '2')
        if choice not in ('1', '2'):
            raise RuntimeError('请选择 1 或 2')
        mode = 'https' if choice == '2' else 'panel'
    site = args.site_name or prompt('站点名称', 'Astriva')
    email = (args.admin_email or prompt('管理员登录账户（邮箱地址）')).strip().lower()
    password = read_utf8(args.password_file).rstrip('\r\n') if args.password_file else prompt('管理员密码（12–128 字节）', secret=True)
    if not args.password_file and password != prompt('再次输入管理员密码', secret=True):
        raise RuntimeError('两次密码不一致')
    if not 2 <= len(site) <= 32 or any(ord(c) < 32 for c in site):
        raise RuntimeError('站点名称需为 2–32 个字符')
    if not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~\-]+@[A-Za-z0-9.-]+\.[A-Za-z0-9-]+", email) or len(email) > 254:
        raise RuntimeError('管理员账户请填写有效邮箱，用于现有统一登录入口')
    if not 12 <= len(password.encode()) <= 128 or any(ord(c) < 32 or ord(c) == 127 for c in password):
        raise RuntimeError('密码需为 12–128 字节且不能包含控制字符')
    domain = ''
    if mode == 'https':
        domain = (args.domain or prompt('面板域名（已解析到本机，不含 https://）')).lower()
        if len(domain) > 253 or '.' not in domain or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', x) for x in domain.split('.')):
            raise RuntimeError('域名格式错误')
        try:
            ipaddress.ip_address(domain)
        except ValueError:
            pass
        else:
            raise RuntimeError('HTTPS 模式需要域名，不能使用 IP')
    port = args.port or (18220 if mode == 'https' else int(prompt('Rust Web 访问端口', '18220')))
    if not 1024 <= port <= 65535:
        raise RuntimeError('Web 端口需在 1024–65535 之间')
    host = args.host or (public_ip() if mode == 'panel' else '127.0.0.1')
    ipaddress.ip_address(host)
    authority = f'[{host}]' if ':' in host else host
    state = dict(mode=mode, site=site, email=email, password=password, domain=domain,
                 port=port, host=host, origin=f'https://{domain}' if domain else f'http://{authority}:{port}',
                 db_name='astriva', db_user='astriva', db_password=os.urandom(24).hex(),
                 data_key=os.urandom(32).hex(), phase='prepared')
    # Check before making persistent changes; an unrelated listener is never displaced.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(('127.0.0.1' if mode == 'https' else '0.0.0.0', port))
    save(state)
    return state


def pg(sql):
    return run(['runuser', '-u', 'postgres', '--', 'psql', '-X', '-v', 'ON_ERROR_STOP=1', '-At', 'postgres'], data=sql, cwd='/').stdout.strip()


def database(s):
    run(['systemctl', 'enable', '--now', 'postgresql'])
    port = int(pg('SHOW port;'))
    if not 1 <= port <= 65535:
        raise RuntimeError('PostgreSQL 返回了无效的监听端口')
    s['db_port'] = port
    # These names/passwords are generated or fixed, never arbitrary SQL identifiers.
    role = pg("SELECT count(*) FROM pg_roles WHERE rolname='astriva';")
    db = pg("SELECT count(*) FROM pg_database WHERE datname='astriva';")
    if role == '0':
        pg("CREATE ROLE astriva LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '" + s['db_password'] + "';")
    if db == '0':
        pg('CREATE DATABASE astriva OWNER astriva;')
    # Refuse to reset an existing unrelated role; verify ownership and saved password.
    if pg("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname='astriva';") != 'astriva':
        raise RuntimeError('已有同名数据库不属于 Astriva，已停止')
    run(['psql', '-X', '-h', '127.0.0.1', '-p', str(port), '-U', 'astriva', '-d', 'astriva', '-At', '-c', 'SELECT 1'],
        env={**os.environ, 'PGPASSWORD': s['db_password']})


def environment(s):
    return dict(DATABASE_URL=f"postgres://astriva:{s['db_password']}@127.0.0.1:{s.get('db_port', 5432)}/astriva",
                ASTRIVA_ORIGIN=s['origin'], ASTRIVA_LISTEN=('127.0.0.1' if s['mode'] == 'https' else '0.0.0.0') + ':' + str(s['port']),
                ASTRIVA_TRUST_PROXY='true' if s['mode'] == 'https' else 'false',
                ASTRIVA_ALLOW_HTTP='false' if s['mode'] == 'https' else 'true',
                ASTRIVA_DATA_KEY=s['data_key'], ASTRIVA_RELEASE_DIR='/usr/local/lib/astriva/releases')


def install_files(s, bundle, maintenance_args=(), maintenance_script=None):
    if run(['id', '-u', 'astriva'], check=False).returncode:
        run(['useradd', '--system', '--user-group', '--home-dir', '/var/lib/astriva', '--shell', '/usr/sbin/nologin', 'astriva'])
    Path('/etc/astriva').mkdir(mode=0o700, exist_ok=True)
    BIN.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    BIN.parent.chmod(0o755)
    # Controller and node delivery binaries are root-owned; the service cannot replace them.
    shutil.copyfile(bundle / 'bin/astriva', str(BIN) + '.next')
    os.chmod(str(BIN) + '.next', 0o755)
    os.replace(str(BIN) + '.next', BIN)
    release = BIN.parent / 'releases'
    release.mkdir(exist_ok=True, mode=0o755)
    release.chmod(0o755)
    for path in (bundle / 'releases').iterdir():
        if path.is_file():
            shutil.copyfile(path, release / path.name)
            os.chmod(release / path.name, 0o755 if '-linux-' in path.name else 0o644)
    atomic(ENV, ''.join(k + '=' + v + '\n' for k, v in environment(s).items()))
    shutil.copyfile(bundle / 'deploy/astriva.service', '/etc/systemd/system/astriva.service')
    os.chmod('/etc/systemd/system/astriva.service', 0o644)
    run(['systemctl', 'daemon-reload'])
    cred = Path('/var/lib/astriva/管理员登录信息.txt')
    if not cred.exists():
        run([str(BIN), 'init-admin', '--email', s['email'], '--site-name', s['site'], '--password-stdin', '--credentials', str(cred)],
            data=s['password'] + '\n', env={**os.environ, **environment(s)})
    run(['python3',str(maintenance_script or bundle/'deploy/configure-maintenance.py'),'--role','controller',*maintenance_args])
    run(['systemctl', 'enable', 'astriva'])
    run(['systemctl', 'restart', 'astriva'])
    for _ in range(60):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{s['port']}/api/health", timeout=2) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(.5)
    raise RuntimeError('面板健康检查失败；请查看 journalctl -u astriva')


def nginx(s, tls=False):
    domain, port = s['domain'], s['port']
    cert = f'/etc/letsencrypt/live/astriva-{domain}'
    proxy = f'''location / {{
        proxy_pass http://127.0.0.1:{port};
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 90s;
    }}'''
    text = f'''# Managed by Astriva. Keep this file when running certbot renew.
server {{
    listen 80;
    server_name {domain};
    location ^~ /.well-known/acme-challenge/ {{ root /var/lib/astriva-acme; }}
    location / {{ return 301 https://$host$request_uri; }}
}}
'''
    if tls:
        text += f'''server {{
    listen 443 ssl;
    server_name {domain};
    ssl_certificate {cert}/fullchain.pem;
    ssl_certificate_key {cert}/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    client_max_body_size 4m;
    {proxy}
}}
'''
    path = Path('/etc/nginx/conf.d/astriva.conf')
    if path.exists() and not read_utf8(path).startswith('# Managed by Astriva.'):
        raise RuntimeError('已有非本安装器管理的 Nginx 配置，拒绝覆盖')
    previous = read_utf8(path) if path.exists() else None
    atomic(path, text, 0o644)
    try:
        run(['nginx', '-t'])
        run(['systemctl', 'enable', '--now', 'nginx'])
        run(['systemctl', 'reload', 'nginx'])
    except Exception:
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            atomic(path, previous, 0o644)
        raise


def https(s):
    Path('/var/lib/astriva-acme').mkdir(parents=True, exist_ok=True, mode=0o755)
    Path('/var/lib/astriva-acme').chmod(0o755)
    # Preserve a working HTTPS configuration on reruns.
    cert = Path('/etc/letsencrypt/live') / ('astriva-' + s['domain']) / 'fullchain.pem'
    nginx(s, tls=cert.exists())
    if not cert.exists():
        run(['certbot', 'certonly', '--webroot', '-w', '/var/lib/astriva-acme', '--non-interactive',
             '--agree-tos', '--register-unsafely-without-email', '--cert-name', 'astriva-' + s['domain'], '-d', s['domain']])
    nginx(s, tls=True)
    atomic(Path('/etc/letsencrypt/renewal-hooks/deploy/astriva-nginx.sh'),
           '#!/bin/sh\nset -eu\n/usr/sbin/nginx -t\n/bin/systemctl reload nginx\n', 0o755)
    run(['systemctl', 'enable', '--now', 'certbot.timer'])


def show(s):
    text = f'''Astriva 安装信息（仅 root 可读；密码为首次安装时设置，后续改密后此文件不会自动更新）
站点名称：{s['site']}
管理员账户：{s['email']}
管理员密码：{s['password']}
访问地址：{s['origin']}/login
Rust Web 端口：{s['port']}
数据库类型：PostgreSQL
数据库地址：127.0.0.1:{s.get('db_port', 5432)}
数据库名称：astriva
数据库账户：astriva
数据库密码：{s['db_password']}
环境配置：{ENV}
管理命令：systemctl status astriva
'''
    if s['mode'] == 'panel':
        text += '当前为 HTTP 直连模式。请配置 HTTPS 反向代理后，将 ASTRIVA_ORIGIN 改为实际 HTTPS 地址，关闭 ASTRIVA_ALLOW_HTTP 并重启。被控接入要求可信 HTTPS。\n'
    else:
        text += '证书自动续签：certbot.timer；验证命令 certbot renew --dry-run。\n'
    atomic(INFO, text)
    print(text + f'信息已保存：{INFO}')


def check_community_installation():
    worker = Path('/usr/local/lib/astriva-maintenance/controller.py')
    if worker.is_file() and "EDITION='community'" not in worker.read_text(encoding='utf-8').splitlines():
        raise RuntimeError('本机已有另一发行渠道的主控，请使用与该实例匹配的安装和更新入口。')


def main():
    if Path('/etc/yjunit/maintenance.json').exists():
        raise RuntimeError('检测到旧版安装，请先通过原面板更新；升级将自动迁移到 Astriva，禁止创建第二套数据库')
    global LOG
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument('--mode', choices=['panel', 'https'])
    parser.add_argument('--site-name')
    parser.add_argument('--admin-email')
    parser.add_argument('--password-file', help='private file containing the initial administrator password')
    parser.add_argument('--domain')
    parser.add_argument('--port', type=int)
    parser.add_argument('--host', help='public IP for direct HTTP mode (automatically detected otherwise)')
    parser.add_argument('--show', action='store_true', help='show previously saved install credentials')
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise RuntimeError('需要 root 权限')
    os.umask(0o077)
    if not args.show:
        check_community_installation()
    BASE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(BASE / 'install.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.show:
            if not STATE.exists():
                raise RuntimeError('没有本安装器保存的部署记录')
            show(json.loads(read_utf8(STATE)))
            return
        release = json.loads(read_utf8(args.bundle / 'release.json'))
        arch = {'x86_64': 'amd64', 'aarch64': 'arm64'}.get(os.uname().machine)
        if release['arch'] != arch:
            raise RuntimeError('二进制架构与本机不符')
        for name, digest in release['files'].items():
            file = (args.bundle / name).resolve()
            if not file.is_relative_to(args.bundle.resolve()) or hashlib.sha256(file.read_bytes()).hexdigest() != digest:
                raise RuntimeError('发布包文件校验失败：' + name)
        distro = dict(l.split('=', 1) for l in read_utf8('/etc/os-release').splitlines() if '=' in l)
        ident, version = (distro.get(k, '').strip('"') for k in ('ID', 'VERSION_ID'))
        if not ((ident == 'debian' and version in ('12', '13')) or (ident == 'ubuntu' and version in ('22.04', '24.04'))):
            raise RuntimeError('一键安装支持 Debian 12/13、Ubuntu 22.04/24.04；其他系统请按手动文档部署')
        if not Path('/run/systemd/system').exists():
            raise RuntimeError('一键部署需要正在运行的 systemd')
        state = settings(args)
        with open(BASE / 'install.log', 'a', encoding='utf-8') as LOG:
            env = {**os.environ, 'DEBIAN_FRONTEND': 'noninteractive'}
            run(['apt-get', 'update', '-qq'], env=env)
            packages = ['ca-certificates', 'postgresql', 'postgresql-client', 'openssl', 'curl']
            if state['mode'] == 'https':
                packages += ['nginx', 'certbot']
            run(['apt-get', 'install', '-y', *packages], env=env)
            database(state)
            state['phase'] = 'database'
            save(state)
            install_files(state, args.bundle)
            state['phase'] = 'panel'
            save(state)
            if state['mode'] == 'https':
                https(state)
            state['phase'] = 'ready'
            state['release'] = release['version']
            save(state)
        show(state)


if __name__ == '__main__':
    try:
        main()
    except (Exception, KeyboardInterrupt) as error:
        print(f'安装未完成：{error}\n日志：{BASE / "install.log"}\n可使用相同命令重试，已保存的账户、数据库密码和数据密钥会保留。', file=sys.stderr)
        sys.exit(1)
