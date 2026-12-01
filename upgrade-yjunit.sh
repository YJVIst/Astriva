#!/usr/bin/env bash
# Migrate a live YJunit controller to the public Astriva release.
set -eu
umask 077
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
command -v python3 >/dev/null || { echo '请先安装 Python 3.9 或以上' >&2; exit 1; }
exec python3 -I - "$@" <<'ASTRIVA_LEGACY_UPGRADE'
"""将本机 YJunit 主控迁移到 Astriva 社区版。以 root 运行，--check 仅预检。"""
import argparse
import fcntl
import hashlib
import http.client
import platform
import tarfile
import urllib.parse
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

# The bridge targets a tested release; subsequent releases use the panel updater.
BRIDGE = 'v0.24.8'
RELEASE_HASH = {
    'amd64': 'f747bac9d7281711a876106b2c7ce0c51f5216e566ec1a04f564fd62fe60aa15',
    'arm64': '397030e61bc312474690af0540affa4c9fa850dd7096c43210f2b2aba10c0ddf',
}
OLD_CONFIG = Path('/etc/yjunit/maintenance.json')
CONFIG = Path('/etc/astriva/maintenance.json')
ENV = CONFIG.parent / 'astriva.env'
UNITS = Path('/etc/systemd/system')
OLD = 'yjunit.service'
OLD_WORKER = 'yjunit-maintenance.service'
NEW = 'astriva.service'
WORKER = 'astriva-maintenance.service'
WORKER_PROGRAM = Path('/usr/local/lib/astriva-maintenance/controller.py')
STATE = Path('/var/lib/astriva-legacy-upgrade')
JOURNAL = STATE / 'current.json'
SOCKET = '/run/astriva-maintenance/control.sock'
DB_UNIT = Path('/run/systemd/system/astriva-yjunit-db-upgrade.service')
PATH = '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'


class Problem(Exception):
    pass


def require(ok, message):
    if not ok:
        raise Problem(message)


def trusted(p, directory=False):
    p = Path(p)
    require(p.is_absolute() and p == p.resolve(), f'路径含链接或不规范：{p}')
    require(p.is_dir() if directory else p.is_file(), f'缺少受管路径：{p}')
    for part in (p, *p.parents):
        st = part.stat()
        require(st.st_uid == 0 and not st.st_mode & 0o022, f'路径须由 root 管理：{part}')
    return p


def exclusive_path(p):
    p = Path(p)
    parent = p.parent
    while not parent.exists():
        require(not parent.is_symlink(), f'目标的上级是链接：{parent}')
        parent = parent.parent
    trusted(parent, True)
    require(not p.exists() and not p.is_symlink(), f'已有同名目标，已停止：{p}')


def atomic(path, raw, mode=0o600):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.legacy-')
    try:
        with os.fdopen(fd, 'wb') as f:
            os.fchmod(f.fileno(), mode)
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        d = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(d)
        finally:
            os.close(d)
    finally:
        Path(tmp).unlink(missing_ok=True)


def phase(j, value):
    j['phase'] = value
    raw = json.dumps(j, ensure_ascii=False, indent=2).encode()
    atomic(Path(j['backup']) / 'migration.json', raw)
    atomic(JOURNAL, raw)


def run(args, **kwargs):
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=kwargs.pop('timeout', 120), **kwargs)
    if result.returncode:
        if args[0] == 'systemctl' and len(args) > 2 and str(args[2]).endswith('.service'):
            raise Problem(f'{args[2]} 操作失败，请查看 journalctl -u {args[2]}')
        raise Problem(f'{Path(args[0]).name} 执行失败，请查看对应服务日志')
    return result.stdout.decode().strip()


def svc(*args):
    return run(['systemctl', *args])


def prop(unit, name):
    return svc('show', '-p', name, '--value', unit)


def is_enabled(unit):
    result = subprocess.run(['systemctl', 'is-enabled', unit], capture_output=True, text=True)
    require(result.stdout.strip() in ('enabled', 'disabled'), f'{unit} 的启动策略不是标准安装配置')
    return result.stdout.strip() == 'enabled'


def status_socket(path):
    class Unix(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX)
            self.sock.settimeout(2)
            self.sock.connect(path)
    conn = Unix('localhost')
    try:
        conn.request('GET', '/status')
        response = conn.getresponse()
        require(response.status == 200, '维护服务未就绪')
        return json.loads(response.read(4 * 1024 * 1024))
    finally:
        conn.close()


def expect_live(unit, binary):
    pid = int(prop(unit, 'MainPID') or 0)
    require(pid > 1 and Path(f'/proc/{pid}/exe').samefile(binary), f'{unit} 未运行指定主程序')


def wait_health(c, target, fresh):
    url = c['health']
    require(re.fullmatch(r'http://(?:127\.0\.0\.1|\[::1\]):[0-9]{1,5}/api/health', url),
            '健康检查须使用回环地址')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(45):
        try:
            expect_live(c['service'], c['binary'])
            with opener.open(url, timeout=2) as res:
                require(json.load(res).get('status') == 'ok', '数据库健康检查未通过')
            if fresh:
                s = status_socket(c['socket'])
                require(s.get('ready') and s.get('current') == target and
                        s.get('repository') == 'YJVIst/Astriva' and
                        s.get('node_repository') == 'YJVIst/Astriva-node', '社区版维护渠道未就绪')
            return
        except (OSError, ValueError, Problem, http.client.HTTPException):
            time.sleep(1)
    raise Problem('服务、数据库或维护接口未通过健康检查')


def old_context():
    if OLD_CONFIG.exists():
        c = json.loads(trusted(OLD_CONFIG).read_bytes())
        require(c['role'] == 'controller' and c['service'] == OLD, '只支持 YJunit 主控')
    else:
        require(prop(OLD_WORKER, 'LoadState') == 'not-found', '旧维护服务存在但缺少配置')
        c = dict(role='controller', service=OLD, binary='/usr/local/lib/yjunit/yjunit',
                 env='/etc/yjunit/yjunit.env', releases='/usr/local/lib/yjunit/releases',
                 data='/var/lib/astriva-maintenance', socket='/run/yjunit-maintenance/control.sock')
    for key in ('binary', 'env'):
        trusted(c[key])
    trusted(c['releases'], True)
    if OLD_CONFIG.exists():
        trusted(c['data'], True)
        require(prop(OLD_WORKER, 'ActiveState') == 'active', '请先恢复旧维护服务')
    else:
        history = json.loads(trusted(JOURNAL).read_bytes()) if JOURNAL.is_file() else {}
        if (history.get('phase') == 'rolled-back' and history['legacy']['data'] == c['data']
                and Path(c['data']).is_dir()):
            trusted(c['data'], True)
        else:
            exclusive_path(c['data'])
    require(Path(c['binary']).name == 'yjunit', '旧程序文件名不匹配')
    expect_live(OLD, c['binary'])
    require(prop(OLD, 'User') not in ('', 'root'), '面板须使用独立非 root 服务账户')
    ver = run([c['binary'], '--version'])
    require(re.fullmatch(r'yjunit \d+\.\d+\.\d+', ver), '未识别为旧版 YJunit')
    return c, ver


def release(stage):
    arch = {'x86_64': 'amd64', 'aarch64': 'arm64', 'arm64': 'arm64'}.get(platform.machine())
    require(arch is not None, '仅支持 Linux amd64 和 arm64')
    name = f'astriva-community-{BRIDGE}-linux-{arch}.tar.gz'
    url = f'https://github.com/YJVIst/Astriva/releases/download/{BRIDGE}/{name}'
    archive = stage / name
    print(f'正在下载并校验 Astriva {BRIDGE} / {arch}。', flush=True)

    class ReleaseRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            u = urllib.parse.urlsplit(newurl)
            require(u.scheme == 'https' and not u.username and not u.password and u.port in (None, 443)
                    and u.hostname in {'github.com', 'release-assets.githubusercontent.com',
                                       'objects.githubusercontent.com', 'github-releases.githubusercontent.com'},
                    '发行包下载重定向地址无效')
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = urllib.request.build_opener(ReleaseRedirect())
    for attempt in range(3):
        sha = hashlib.sha256()
        try:
            with opener.open(url, timeout=60) as response, archive.open('wb') as out:
                while chunk := response.read(1024 * 1024):
                    require(out.tell() + len(chunk) <= 512 * 1024**2, '发行包超过大小限制')
                    sha.update(chunk)
                    out.write(chunk)
            require(sha.hexdigest() == RELEASE_HASH[arch], '发行包 SHA256 不匹配，已停止')
            break
        except (OSError, http.client.HTTPException):
            if attempt == 2:
                raise Problem('无法下载 Astriva 官方发行包，请检查到 github.com 的连接后重试')
            time.sleep(attempt + 1)
    bundle = stage / 'bundle'
    with tarfile.open(archive, 'r:gz') as t:
        for rel in ('bin/astriva', 'deploy/maintenance.py', 'deploy/configure-maintenance.py', 'components.json'):
            member = t.getmember('Astriva/' + rel)
            require(member.isfile(), '发行包文件类型错误')
            dest = bundle / rel
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with t.extractfile(member) as src, dest.open('xb') as out:
                shutil.copyfileobj(src, out)
            dest.chmod(0o700 if rel == 'bin/astriva' else 0o600)
    components = json.loads((bundle / 'components.json').read_bytes())
    require(components.get('edition') == 'community' and components.get('version') == BRIDGE
            and run([bundle / 'bin/astriva', '--version']) == 'astriva ' + BRIDGE[1:],
            '程序版本或发行渠道与预期不一致')
    return bundle


def module(path):
    spec = importlib.util.spec_from_file_location('verified_maintenance', trusted(path))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    require(m.EDITION == 'community' and m.REPO == 'YJVIst/Astriva', '发行渠道不匹配')
    return m


def pg_setup(c):
    os.environ['PATH'] = PATH
    os.environ.pop('LD_LIBRARY_PATH', None)
    if c.get('pg_client_dir'):
        pg = trusted(c['pg_client_dir'], True)
        for name in ('psql', 'pg_dump', 'pg_restore'):
            trusted(pg / 'bin' / name)
        trusted(pg / 'lib', True)
        os.environ.update(PATH=f'{pg}/bin:{PATH}', LD_LIBRARY_PATH=str(pg / 'lib'))


def preflight(m, c):
    pg_setup(c)
    m.CFG = c
    m.ROOT = Path(c['data']) if Path(c['data']).is_dir() else STATE
    e = m.preflight()
    owned = m.sql(e, "SELECT pg_get_userbyid(datdba)=current_user FROM pg_database WHERE datname=current_database()")
    require(owned == 't', '请使用原面板数据库的专属所有者连接')
    require(m.sql(e, "SELECT count(*) FROM pg_namespace WHERE nspname NOT IN ('public','information_schema') AND nspname !~ '^pg_'") == '0'
            and m.sql(e, "SELECT count(*) FROM pg_extension WHERE extname<>'plpgsql'") == '0',
            '检测到额外 schema 或扩展，此数据库需单独迁移')
    ledger = m.sql(e, "SELECT version||':'||encode(checksum,'hex') FROM public._sqlx_migrations WHERE success ORDER BY version")
    require(m.sql(e, 'SELECT count(*) FROM public._sqlx_migrations WHERE NOT success') == '0'
            and hashlib.sha256(ledger.encode()).hexdigest() in LEGACY_LEDGERS,
            '数据库迁移记录不属于已核对的旧版发行线；请保留现场，单独核查')
    if m.sql(e, "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name='nodes' AND column_name='protocol')") == 't':
        supported = "'anytls','shadowsocks','vmess','vless','trojan','hysteria','hysteria2','tuic','naive','socks','http','mixed','snell','shadowtls'"
        require(m.sql(e, f"SELECT count(*) FROM public.nodes WHERE protocol NOT IN ({supported})") == '0',
                '数据库含社区版无法提供的节点协议，请先核对原发行线')
    for p in (Path(c['data']) / 'jobs').glob('*.json'):
        require(json.loads(p.read_bytes()).get('state') not in ('running', 'pending'), '有维护任务正在执行')
    return e


def mapped_unit(c):
    fragment = trusted(prop(OLD, 'FragmentPath'))
    require(fragment == UNITS / OLD, '请使用 systemd 本机安装的主控服务')
    text = svc('cat', '--no-pager', OLD)
    files = [line[2:] for line in text.splitlines() if line.startswith('# /')]
    for f in files:
        trusted(f)
    # Reject overrides that select a different executable, environment file or worker.
    pattern = r'(?m)^ExecStart=(\S*/)(yjunit)(\s+serve\s*)$'
    require(len(re.findall(r'(?m)^ExecStart=', text)) == 1 and len(re.findall(pattern, text)) == 1,
            '旧服务包含自定义启动命令，无法安全替换')
    text = re.sub(pattern, r'ExecStart=\1astriva\3', text)
    line = 'EnvironmentFile=' + c['env']
    require(text.splitlines().count(line) == 1 and len(re.findall(r'(?m)^EnvironmentFile=', text)) == 1,
            '旧服务的环境文件与维护配置不一致')
    return text.replace(line + '\n', 'EnvironmentFile=' + str(ENV) + '\n').replace('Description=YJunit', 'Description=Astriva')


def target_files(c):
    return [Path(c['binary']).with_name('astriva'), ENV, CONFIG, WORKER_PROGRAM, UNITS / NEW,
            UNITS / WORKER, UNITS / (NEW + '.d') / 'maintenance.conf']


def check_target(c):
    for p in target_files(c):
        exclusive_path(p)
    for unit in (NEW, WORKER):
        require(prop(unit, 'LoadState') == 'not-found', f'{unit} 已被其他安装占用')
        exclusive_path(UNITS / (unit + '.d'))
    exclusive_path(DB_UNIT)
    exclusive_path(Path(SOCKET).parent)


def new_env(c):
    lines = Path(c['env']).read_text().splitlines()
    result = []
    seen = set()
    for line in lines:
        if '=' in line and not line.lstrip().startswith('#'):
            key, value = line.split('=', 1)
            if key.startswith('YJUNIT_'):
                key = 'ASTRIVA_' + key[7:]
            require(key not in seen, '环境文件含重复配置项')
            seen.add(key)
            line = key + '=' + (SOCKET if key == 'ASTRIVA_MAINTENANCE_SOCKET' else value)
        result.append(line)
    return ('\n'.join(result) + '\n').encode()


def restore_db(m, c, folder, expected):
    pg_setup(c)
    m.CFG = c
    m.ROOT = folder
    dump = folder / 'database.dump'
    require(m.digest(dump) == expected, '回退数据库备份摘要不一致')
    pg = m.database_env(m.environment())
    # A single transaction includes both schema replacement and the entire restore.
    with tempfile.TemporaryFile(dir=folder) as sql:
        sql.write(b'DROP SCHEMA public CASCADE;\n')
        sql.flush()
        subprocess.run(['pg_restore', '--file=-', str(dump)],
                       stdout=sql, stderr=subprocess.DEVNULL, check=True, timeout=3600, env=pg)
        sql.seek(0)
        run(['psql', '-X', '-q', '--single-transaction', '-v', 'ON_ERROR_STOP=1', '-f', '-'],
            stdin=sql, env=pg, timeout=3600)


def rollback(j, m):
    c = j['legacy']
    folder = trusted(j['backup'], True)
    print('正在回退到升级前的 YJunit。', flush=True)
    require(trusted(c['env']).read_bytes() == (folder / 'environment').read_bytes(), '旧环境文件已被修改，请核对快照后再回退')
    if j.get('db_dirty'):
        require(m.digest(folder / 'database.dump') == j['dump_sha256'], '回退快照摘要校验失败')
    phase(j, 'rolling-back')
    if j.get('files_owned'):
        if prop(DB_UNIT.name, 'LoadState') != 'not-found':
            svc('stop', DB_UNIT.name)
        for unit in (WORKER, NEW):
            if prop(unit, 'LoadState') != 'not-found':
                svc('stop', unit)
                svc('disable', unit)
    if j.get('db_dirty'):
        restore_db(m, c, folder, j['dump_sha256'])
    if j.get('files_owned'):
        for p in [DB_UNIT, *target_files(c)]:
            p.unlink(missing_ok=True)
        drop = UNITS / (NEW + '.d')
        if drop.is_dir() and not any(drop.iterdir()):
            drop.rmdir()
    svc('daemon-reload')
    j['db_dirty'] = False
    phase(j, 'restarting-old')
    for unit, enabled in j['old_units'].items():
        svc('enable' if enabled else 'disable', unit)
    svc('start', *j['old_units'])
    wait_health(c, '', False)
    phase(j, 'rolled-back')
    print('已恢复旧服务。备份保存在 ' + str(folder), flush=True)


def cutover(j):
    cfg = json.loads(trusted(CONFIG).read_bytes())
    print('数据库迁移完成，正在切换主控监听端口。', flush=True)
    try:
        svc('enable', NEW, WORKER)
        svc('start', WORKER, NEW)
        wait_health(cfg, BRIDGE[1:], True)
    except Exception as err:
        raise Problem('主控切换尚未完成，重新运行此脚本可继续。请检查 journalctl -u astriva -u astriva-maintenance') from err
    phase(j, 'complete')
    print(f"已升级至 Astriva 社区版 {BRIDGE}。备份保存在 {j['backup']}。后续请使用后台「面板更新」。")


def migrate(m, c, j, bundle, unit, env):
    folder = Path(j['backup'])
    try:
        phase(j, 'preparing')
        if OLD_WORKER in j['old_units']:
            svc('stop', OLD_WORKER)
        svc('stop', OLD)
        for u in j['old_units']:
            svc('disable', u)
        e = preflight(m, c)
        print('旧服务已停止，正在创建数据库一致性备份。', flush=True)
        dump = folder / 'database.dump'
        run(['pg_dump', '--format=custom', '--schema=public', '--file', str(dump)],
            env=m.database_env(e), timeout=3600)
        os.chmod(dump, 0o600)
        listing = run(['pg_restore', '--list', str(dump)], timeout=120)
        require(re.search(r' SCHEMA - public(?: |$)', listing, re.M), '备份中缺少 public schema 定义')
        j['dump_sha256'] = m.digest(dump)
        check_target(c)
        j['files_owned'] = True
        phase(j, 'installing')
        ENV.parent.mkdir(mode=0o700, exist_ok=True)
        binary = Path(c['binary']).with_name('astriva')
        m.replace(bundle / 'bin/astriva', binary)
        atomic(ENV, env)
        atomic(UNITS / NEW, (unit + '\n').encode(), 0o644)
        svc('daemon-reload')
        args = [sys.executable, '-I', str(bundle / 'deploy/configure-maintenance.py'),
                '--role', 'controller', '--binary', str(binary), '--env', str(ENV),
                '--service', NEW, '--releases', c['releases'], '--data', c['data']]
        if c.get('pg_client_dir'):
            args.extend(['--pg-client-dir', c['pg_client_dir']])
        run(args)
        cfg = json.loads(trusted(CONFIG).read_bytes())
        require(cfg['health'] == c['health'], '新版监听地址与旧实例不一致')
        j['db_dirty'] = True
        phase(j, 'starting')
        # Apply SQL under the original system account and bind mounts, without a listener.
        db_only, n = re.subn(r'(?m)^(ExecStart=\S+/astriva)\s+serve[ \t]*$', r'\1 migrate', unit)
        require(n == 1, '无法创建独立的数据库迁移服务')
        atomic(DB_UNIT, (db_only + '\n[Service]\nType=oneshot\nRestart=no\nTimeoutStartSec=1h\n').encode(), 0o644)
        svc('daemon-reload')
        run(['systemctl', 'start', DB_UNIT.name], timeout=3700)
        DB_UNIT.unlink()
        svc('daemon-reload')
        for attempt in range(20):
            try:
                require(status_socket(cfg['socket']).get('current') == BRIDGE[1:], '维护服务版本不匹配')
                break
            except (OSError, http.client.HTTPException):
                if attempt == 19:
                    raise Problem('维护服务未启动，请查看 journalctl -u astriva-maintenance')
                time.sleep(.5)
        # From here the new server may have accepted real writes. Never restore
        # an earlier database automatically once the public listener can open.
        phase(j, 'cutover')
    except BaseException:
        rollback(j, m)
        raise
    cutover(j)


def main():
    parser = argparse.ArgumentParser(prog='upgrade-yjunit.sh', description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument('--check', action='store_true', help='下载校验并预检，保持旧服务在线')
    actions.add_argument('--rollback', action='store_true', help='恢复上一次升级前的快照')
    parser.add_argument('--discard-new-writes', action='store_true', help='确认丢弃升级成功后的新增数据')
    a = parser.parse_args()
    require(os.geteuid() == 0 and sys.version_info >= (3, 9), '需要 root 和 Python 3.9 或以上')
    require(not a.discard_new_writes or a.rollback, '--discard-new-writes 须配合 --rollback')
    os.umask(0o077)
    os.environ['PATH'] = PATH
    if not STATE.exists():
        exclusive_path(STATE)
        STATE.mkdir(mode=0o700)
    trusted(STATE, True)
    lock = (STATE / 'upgrade.lock').open('a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Problem('已有迁移任务在运行') from None
    j = json.loads(trusted(JOURNAL).read_bytes()) if JOURNAL.exists() else None
    if j and j['phase'] == 'complete' and not a.rollback:
        cfg = json.loads(trusted(CONFIG).read_bytes())
        current = run([trusted(cfg['binary']), '--version']).removeprefix('astriva ')
        wait_health(cfg, current, True)
        print('本机已迁移至 Astriva 社区版 v' + current)
        return
    if j and j['phase'] == 'cutover' and not a.rollback:
        require(not a.check, '正在切换主控，请重新运行脚本完成健康检查')
        cutover(j)
        return
    if a.rollback or (j and j['phase'] not in ('complete', 'rolled-back')):
        require(j, '本机没有此脚本生成的迁移记录')
        if j['phase'] == 'rolled-back':
            print('已经回退至 YJunit。')
            return
        if a.check:
            raise Problem('上次迁移中断，请重新执行脚本恢复，或指定 --rollback')
        if j['phase'] in ('complete', 'cutover'):
            require(a.discard_new_writes, '回退会丢弃快照后的全部新数据；确认后加 --discard-new-writes')
            cfg = json.loads(trusted(CONFIG).read_bytes())
            require(not any(json.loads(p.read_bytes()).get('state') in ('running', 'pending')
                            for p in (Path(cfg['data']) / 'jobs').glob('*.json')), '请等待当前维护任务结束后回退')
            require(run([trusted(cfg['binary']), '--version']) == 'astriva ' + BRIDGE[1:],
                    '面板已再次升级；请按对应版本的数据库备份单独恢复')
        rollback(j, module(Path(j['backup']) / 'maintenance.py'))
        return
    c, version = old_context()
    check_target(c)
    unit = mapped_unit(c)
    env = new_env(c)
    # Use the original data volume for the archive, rollback dump and temporary restore.
    parent = Path(c['data']) if OLD_CONFIG.exists() else STATE
    with tempfile.TemporaryDirectory(prefix='legacy-download-', dir=parent) as tmp:
        bundle = release(Path(tmp))
        m = module(bundle / 'deploy/maintenance.py')
        e = preflight(m, c)
        if 'health' not in c:
            listen = e.get('ASTRIVA_LISTEN', '127.0.0.1:18220')
            c['health'] = 'http://' + ('[::1]' if listen.startswith('[') else '127.0.0.1') + ':' + str(int(listen.rsplit(':',1)[1])) + '/api/health'
        wait_health(c, '', False)
        print(f'预检通过：{version} → Astriva 社区版 {BRIDGE}。', flush=True)
        if a.check:
            return
        folder = Path(tempfile.mkdtemp(prefix='legacy-backup-', dir=parent))
        shutil.copyfile(bundle / 'deploy/maintenance.py', folder / 'maintenance.py')
        shutil.copyfile(c['env'], folder / 'environment')
        shutil.copyfile(c['binary'], folder / 'yjunit')
        if OLD_CONFIG.exists():
            shutil.copyfile(OLD_CONFIG, folder / 'maintenance.json')
        atomic(folder / 'yjunit.service', svc('cat', OLD).encode())
        old_units = {OLD: is_enabled(OLD)}
        if OLD_CONFIG.exists():
            old_units[OLD_WORKER] = is_enabled(OLD_WORKER)
        j = dict(legacy=c, backup=str(folder), old_units=old_units, target=BRIDGE)
        migrate(m, c, j, bundle, unit, env)


# SHA256 of ordered SQLx (version, SHA384 checksum) rows at official YJunit releases.
LEGACY_LEDGERS = {
    'b0381e22fcc6c06df4f0ca180cafdd7477786e1e7be666bd2a9c0adf9c4a7020',  # v0.6.0
    'b123c2a9a283b24917d3b62a0c4cd44145c0f45d7c544802a95d7dafbae46036',  # v0.7.1
    'acbe3a6d287604417cc7336800b99620a3e5350679f0e3265c92ac9d04d8475c',  # v0.8.0
    'fbbd1c5b7920e196dc93064e06e042ee11142c57d274ef77ee4323684d272504',  # v0.8.2
    'f964870d6e97262428238164e373951acabb97f898a3c8257e2ec1e4e7c4bf71',  # v0.9.0
    'd26301faeeb7a30bbe2575c7b66613695ba7581accc2f0234bac419cb593b71b',  # v0.10.0
    '5501512d0a6b693a6e2b2258bcbcb9bc6b44a01613fd6f76423837ad86ed7efa',  # v0.10.1
    '11a56b1c1710defcc7f8f963a59b33b02432a3a379c48c11e840944be4619c7c',  # v0.10.3
    'a4862ff88cfdd6131195a087063d2fee702f64b6417141d4e9820ded6d4feb7c',  # v0.10.4
    '2369a27a68d302df0f7fa8198663ce2a6d8c2cbd330b87f0263ee3802b0203ac',  # v0.10.5
    '71426ec86e07462d4fd24f8f4d7d269eeea41a0f27276f4d24161849972f358a',  # v0.10.6
    'd324bad22f4fe07af96455f70689ef8e87cf468eee14ff0c998034ed55956f0f',  # v0.10.7
    '304e881e3568f669ed66cf06d626d3b0f57742f1b9179641a934ba1567cf0e09',  # v0.11.0
    'f76a72f927ea7ffe2ea653179c7b672ce593ad11325a67fabc301ee74614e755',  # v0.12.0
    '7a9a07a72234a609e434376653124a31bdaafdf364ad2bd9038d466f28e68538',  # v0.13.0
    '95e40f444134b86b7564fffb9853c8c100b29e007d524e33c360673a491877fe',  # v0.13.2
    'dd94562ef7258adbcdb4eeb20f1b9774e5471b055959d658bf370ac0a470182c',  # v0.14.0
    '23ecea56e0c1c805d2a705be4b91790dfeab5a9ad181f76f2a416a107318b850',  # v0.15.0
    '87b3ddccd37fa18a720c4b76198bd584b493d706a52218a0ff7f28c997a9f347',  # v0.15.1
    'a49dc455f5b8bec77ffdec67d2c67cb6ad7e7690881aa814fc0255619d7d5121',  # v0.16.0
    '41c12e6a8a2e431af18a7ec114c2873faaac922f226c46b4dc119ac4632d204c',  # v0.17.0
    'b95cfbae54537b09b05aef871127bedc5529d46ced2d0ecbad965f2f1100f7ec',  # v0.18.0
    '7c87482732836a09ece7f31a5562389af237beaf76a2081c6e3c1cd3d3840239',  # v0.19.0
}

if __name__ == '__main__':
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        main()
    except (Exception, KeyboardInterrupt) as error:
        # SQL, database URLs and environment contents must never appear on the console.
        known = isinstance(error, Problem) or type(error).__module__ == 'verified_maintenance'
        print('升级未完成。' + (str(error) if known else '请检查网络、数据库或本机服务日志。'), file=sys.stderr)
        if JOURNAL.is_file():
            print(f'迁移进度与备份位置可在 {JOURNAL} 查看。', file=sys.stderr)
        sys.exit(1)
ASTRIVA_LEGACY_UPGRADE
