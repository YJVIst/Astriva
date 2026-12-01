#!/usr/bin/env bash
# Bootstrap the verified Astriva community release.
set +x
set -Eeuo pipefail
umask 077
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
[[ $EUID == 0 ]] || { echo '请以 root 运行'; exit 1; }
if ! command -v python3 >/dev/null || [[ ! -s /etc/ssl/certs/ca-certificates.crt ]]; then
  command -v apt-get >/dev/null || { echo '请先安装 Python 3 和 CA 证书'; exit 1; }
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y python3 ca-certificates
fi
python3 -I - "$@" <<'ASTRIVA_INSTALL_PY'
import argparse, contextlib, fcntl, getpass, hashlib, importlib.util, json, os
from pathlib import Path, PurePosixPath
import platform, re, shutil, signal, stat, subprocess, sys, tarfile, tempfile, time, socket, http.client
import urllib.error, urllib.parse, urllib.request, uuid, warnings

REPO = 'YJVIst/Astriva'
API = 'https://api.github.com/repos/' + REPO
CDN = {'release-assets.githubusercontent.com', 'objects.githubusercontent.com', 'github-releases.githubusercontent.com'}
TOKEN_KEYS = ('GH_TOKEN','GITHUB_TOKEN','GH_ENTERPRISE_TOKEN','GITHUB_ENTERPRISE_TOKEN','GITHUB_AUTH_TOKEN')
class Failure(Exception): pass
def need(ok, message):
    if not ok: raise Failure(message)
def version(value):
    need(isinstance(value,str) and re.fullmatch(r'v?\d+\.\d+\.\d+',value), '版本号须为 v数字.数字.数字')
    return tuple(map(int,value.lstrip('v').split('.')))
def digest(path):
    h=hashlib.sha256()
    with open(path,'rb') as f:
        while True:
            b=f.read(1024*1024)
            if not b: break
            h.update(b)
    return h.hexdigest()
def clean_env(): return {k:v for k,v in os.environ.items() if k not in TOKEN_KEYS}
def run(args, **kw):
    p=subprocess.run(args,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=clean_env(),**kw)
    need(p.returncode==0,'本机命令失败：'+Path(args[0]).name+'；请检查相应服务日志')
    return p.stdout.decode().strip()
def trusted(path, directory=False):
    p=Path(path)
    need(p.is_absolute() and not p.is_symlink(), '维护路径必须是绝对路径且不能是符号链接')
    for x in (p,*p.parents):
        st=x.stat();need(st.st_uid==0 and not st.st_mode&0o022 and not x.is_symlink(),'维护路径必须由 root 拥有且不可被其他用户写入')
    need(p.is_dir() if directory else p.is_file(),'维护路径类型不正确')
    return p

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args): return None
class Client:
    def __init__(self):
        self.opener=urllib.request.build_opener(NoRedirect())
    def request(self,url,limit,path=None,asset=False):
        need(url.startswith(API+'/releases/'),'下载起点不属于固定仓库 API')
        for attempt in range(3):
            current=url
            try:
                for hop in range(6):
                    u=urllib.parse.urlsplit(current)
                    need(u.scheme=='https' and not u.username and not u.password and not u.fragment and u.port in (None,443),'下载地址不安全')
                    headers={'User-Agent':'Astriva-Community-Installer/1','Accept':'application/octet-stream' if asset else 'application/vnd.github+json'}
                    if hop==0:
                        need(current==url and u.hostname=='api.github.com','API 地址错误')
                        headers['X-GitHub-Api-Version']='2022-11-28'
                    else:
                        need(asset and u.hostname in CDN,'拒绝不受信任的下载重定向')
                    req=urllib.request.Request(current,headers=headers)
                    try: response=self.opener.open(req,timeout=45)
                    except urllib.error.HTTPError as e:
                        if e.code in (301,302,303,307,308):
                            location=e.headers.get('Location','');e.close();need(asset and location,'发行信息不应重定向')
                            current=urllib.parse.urljoin(current,location);need(len(current)<=16384,'重定向地址过长');continue
                        raise
                    with response:
                        need(response.status==200,'下载响应状态异常')
                        need(int(response.headers.get('Content-Length','0'))<=limit,'下载文件超过限制')
                        total=0;chunks=[]
                        with (open(path,'wb') if path else contextlib.nullcontext()) as output:
                            if path:os.chmod(path,0o600)
                            while True:
                                b=response.read(min(1024*1024,limit+1-total))
                                if not b:break
                                total+=len(b);need(total<=limit,'下载文件超过限制')
                                if path:output.write(b)
                                else:chunks.append(b)
                        return total if path else b''.join(chunks)
                raise Failure('下载重定向次数过多')
            except urllib.error.HTTPError as e:
                code=e.code;e.close()
                if code in (429,500,502,503,504) and attempt<2:time.sleep(1+attempt);continue
                if code in (401,403,404):raise Failure('GitHub 拒绝访问或找不到发行版。请确认已接受仓库邀请、令牌有效且有该仓库的 Contents 读取权限；也可能触发 API 限流。') from None
                raise Failure('GitHub 下载失败，HTTP '+str(code)) from None
            except (urllib.error.URLError,TimeoutError,ConnectionError):
                if attempt<2:time.sleep(1+attempt);continue
                raise Failure('无法连接 GitHub，请检查网络、系统时间与 CA 证书') from None
    def release(self,tag):
        if tag!='latest':version(tag);need(tag.startswith('v'),'指定版本须带 v 前缀')
        data=json.loads(self.request(API+'/releases/'+('latest' if tag=='latest' else 'tags/'+tag),2*1024**2))
        need(isinstance(data,dict) and not data.get('draft') and not data.get('prerelease'),'只支持正式发行版')
        version(data.get('tag_name'));need(data['tag_name'].startswith('v'),'发行版本格式不正确')
        need(tag=='latest' or data['tag_name']==tag,'发行版本不匹配')
        need(isinstance(data.get('assets'),list),'发行版缺少附件')
        return data
    def asset(self,release,name,path,limit):
        matches=[a for a in release['assets'] if a.get('name')==name]
        need(len(matches)==1,'发行版缺少或重复附件：'+name);a=matches[0]
        need(type(a.get('id')) is int and a['id']>0 and a.get('state')=='uploaded','附件状态无效')
        h=a.get('digest','');need(re.fullmatch(r'sha256:[a-f0-9]{64}',h),'GitHub 附件缺少 SHA256 摘要，拒绝执行')
        size=a.get('size');need(type(size) is int and 0<size<=limit,'附件大小无效')
        n=self.request(API+'/releases/assets/'+str(a['id']),limit,path,True)
        need(n==size and digest(path)==h[7:],'附件与 GitHub 摘要不一致：'+name)
        return h[7:]

def extract(archive,stage):
    total=0;seen=set()
    with tarfile.open(archive,'r:*') as t:
        for m in t:
            p=PurePosixPath(m.name)
            need(not p.is_absolute() and '..' not in p.parts and p.parts and p.parts[0]=='Astriva' and p.as_posix()==m.name.rstrip('/') and (m.isdir() or m.isfile()),'安装包包含不安全路径、链接或特殊文件')
            name=p.as_posix();need(name not in seen,'安装包包含重复路径');seen.add(name);total+=m.size
            need(len(seen)<=20000 and total<=2*1024**3,'安装包解压大小超过限制')
            dest=stage.joinpath(*p.parts)
            if m.isdir():dest.mkdir(parents=True,exist_ok=True,mode=0o700)
            else:
                dest.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
                with open(dest,'xb') as out:
                    os.chmod(dest,0o700 if m.mode&0o111 else 0o600)
                    with t.extractfile(m) as src:shutil.copyfileobj(src,out)
    return stage/'Astriva'
def validate_bundle(root,tag,arch,components):
    m=json.loads((root/'release.json').read_text())
    need(m.get('version')==tag and m.get('arch')==arch and isinstance(m.get('files'),dict),'包内版本、架构或文件清单无效')
    files={str(p.relative_to(root)) for p in root.rglob('*') if p.is_file() and p!=root/'release.json'}
    need(set(m['files'])==files,'安装包包含未校验文件或缺少文件')
    for name,h in m['files'].items():
        p=PurePosixPath(name);need(not p.is_absolute() and '..' not in p.parts and p.as_posix()==name and re.fullmatch('[a-f0-9]{64}',h),'包内文件清单无效')
        need(digest(root/name)==h,'包内文件校验失败')
    for name in ['bin/astriva','deploy/install.py','deploy/maintenance.py','deploy/configure-maintenance.py','components.json']:
        need(name in files,'安装包缺少必需文件')
    need(json.loads((root/'components.json').read_text())==components,'组件清单不一致')
    need(components.get('version')==tag and components.get('controller')==tag[1:] and components.get('maintenance_api')==1 and components.get('edition')=='community','不兼容的主控组件清单')
    need((root/'releases').is_dir(),'安装包缺少兼容目录')
def download(client,release,stage,arch):
    tag=release['tag_name'];name=f'astriva-community-{tag}-linux-{arch}.tar.gz'
    print('正在下载 '+tag+' / '+arch+' …',flush=True)
    client.asset(release,'SHA256SUMS',stage/'SHA256SUMS',128*1024)
    hashes={}
    for asset,limit in [('components.json',128*1024),(name,512*1024**2)]:
        hashes[asset]=client.asset(release,asset,stage/asset,limit)
    lines=[line.split() for line in (stage/'SHA256SUMS').read_text().splitlines()]
    for name,h in hashes.items():
        matches=[v[0] for v in lines if len(v)==2 and v[1]==name]
        need(matches==[h],'GitHub 摘要与 SHA256SUMS 不一致')
    components=json.loads((stage/'components.json').read_text())
    root=extract(stage/f'astriva-community-{tag}-linux-{arch}.tar.gz',stage);validate_bundle(root,tag,arch,components)
    need(run([str(root/'bin/astriva'),'--version'],timeout=20)=='astriva '+tag[1:],'二进制版本不匹配')
    print('GitHub 摘要、SHA256SUMS、包内文件清单与程序版本验证通过。',flush=True)
    return root,components

def maintenance_context(a):
    config=trusted(Path(a.maintenance_config));cfg=json.loads(config.read_text())
    need(cfg.get('role')=='controller','配置不是主控维护服务')
    for k in ['binary','env']:trusted(Path(cfg[k]))
    for k in ['data','releases']:trusted(Path(cfg[k]),True)
    need(re.fullmatch(r'[A-Za-z0-9@_.-]+\.service',a.maintenance_service),'维护服务名称无效')
    need(run(['systemctl','is-active',a.maintenance_service],timeout=20)=='active','维护服务未运行，请先启用现有维护服务')
    pid=int(run(['systemctl','show',a.maintenance_service,'-p','MainPID','--value'],timeout=20))
    need(pid>1,'无法识别维护服务进程')
    argv=Path('/proc/'+str(pid)+'/cmdline').read_bytes().decode().rstrip('\0').split('\0')
    need(len(argv)==4 and argv[2]=='--config' and Path(argv[3]).resolve()==config.resolve(),'维护服务与指定配置不匹配')
    program=trusted(Path(argv[1]));need(program.suffix=='.py','未知维护程序格式')
    return cfg,program

def wait_maintenance(cfg, timeout=120):
    class UnixHTTP(http.client.HTTPConnection):
        def connect(self):
            self.sock=socket.socket(socket.AF_UNIX);self.sock.settimeout(2);self.sock.connect(cfg['socket'])
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        if cfg.get('service')=='yjunit.service' and Path('/etc/astriva/maintenance.json').is_file():
            cfg=json.loads(trusted(Path('/etc/astriva/maintenance.json')).read_text())
        connection=UnixHTTP('localhost',timeout=2)
        try:
            connection.request('GET','/status');response=connection.getresponse()
            raw=response.read(2*1024**2)
            if response.status==200 and json.loads(raw).get('ready'):return
        except (OSError,ValueError,http.client.HTTPException):pass
        finally:connection.close()
        time.sleep(.2)
    raise Failure('维护服务尚未恢复就绪；请检查该维护服务日志及回退任务，不要重复安装面板')

def busy_jobs(folder):
    return any(json.loads(p.read_text()).get('state') in ('running','pending') for p in (folder/'jobs').glob('*.json'))
class SafeOS:
    def __getattr__(self,name):return getattr(os,name)
    def _exit(self,status):
        need(status==0,'维护程序异常退出') # Caller restarts systemd after releasing the shared lock.
def update(a,root,components,release,expected):
    cfg,program=maintenance_context(a);data=Path(cfg['data'])
    need(run([cfg['binary'],'--version'],timeout=20)in ('astriva '+expected,'yjunit '+expected),'下载期间主控版本发生变化，请重新运行')
    need(not busy_jobs(data),'已有更新/备份/恢复任务，请等待完成后再运行')
    spec=importlib.util.spec_from_file_location('astriva_maintenance',program);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
    need(getattr(m,'EDITION',None)=='community','此更新脚本仅适用于社区版安装')
    m.CFG=cfg;m.ROOT=data;m.os=SafeOS()
    # Match the configured PostgreSQL client snapshot used by directory/Baota installations.
    if cfg.get('pg_client_dir'):
        pg=trusted(Path(cfg['pg_client_dir']),True)
        for name in ['psql','pg_dump','pg_restore']:trusted(pg/'bin'/name)
        trusted(pg/'lib',True);os.environ['PATH']=str(pg/'bin')+':'+os.environ['PATH'];os.environ['LD_LIBRARY_PATH']=str(pg/'lib')
    try:m.preflight() # Do not stop any service if backup prerequisites are missing.
    except m.Failure as e:raise Failure(str(e)) from None
    lock=None;stopping=False;j=None
    try:
        print('准备维护任务；主控将短暂停止以创建一致性回退快照。',flush=True)
        stopping=True;run(['systemctl','stop',a.maintenance_service],timeout=90)
        fd=os.open(data/'service.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600);lock=os.fdopen(fd,'a')
        need(os.fstat(lock.fileno()).st_uid==0,'维护锁所有者无效')
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise Failure('另一个维护进程正在运行') from None
        # If a panel job raced the stop, let its existing recovery journal finish; do not start ours.
        need(not busy_jobs(data),'检测到并发维护任务；已放弃本次更新，维护服务重启后将恢复该任务，请稍后重试')
        m.bundle=lambda tag,directory,**kw:(root,{'version':release['tag_name'],'components':components})
        old_phase=m.phase
        def phase(j,text,percent):
            old_phase(j,text,percent);print(str(percent)+'% '+text,flush=True)
        m.phase=phase
        j={'id':uuid.uuid4().hex,'kind':'update','state':'running','phase':'社区版脚本更新','progress':0,'created_at':m.now(),'monitor_hash':os.urandom(32).hex()}
        m.save(m.job_path(j['id']),j);need(m.LOCK.acquire(False),'维护锁冲突')
        m.perform(j,{'kind':'update','version':release['tag_name']})
        need(j.get('state')=='succeeded',j.get('error','更新失败；请查看本机维护日志和回退快照'))
    finally:
        if lock:lock.close()
        if stopping:
            run(['systemctl','start',a.maintenance_service],timeout=90)
            wait_maintenance(cfg)
            if Path('/etc/astriva/maintenance.json').is_file():data=Path(json.loads(trusted(Path('/etc/astriva/maintenance.json')).read_text())['data'])
    print('更新成功：'+release['tag_name']+'；回退快照：'+str(data/'rollback'/j['id']),flush=True)

def main():
    os.umask(0o077)
    p=argparse.ArgumentParser(description='Astriva 社区版安装与更新。发行包来自 YJVIst/Astriva。')
    p.add_argument('--update',action='store_true',help='升级已有主控，使用已有维护配置及备份/回滚流程')
    p.add_argument('--version',default='latest',help='latest 或 v0.13.1 等正式版本')
    p.add_argument('--download-only',type=Path,help='仅下载校验到一个尚不存在的目录，不安装或更新')
    p.add_argument('--check-only',action='store_true',help='仅检查更新版本，不下载部署包或停止服务；须与 --update 一起使用')
    p.add_argument('--maintenance-config',default='/etc/astriva/maintenance.json')
    p.add_argument('--maintenance-service',default='astriva-maintenance.service')
    p.add_argument('--mode',choices=['panel','https']);p.add_argument('--site-name');p.add_argument('--admin-email');p.add_argument('--password-file');p.add_argument('--domain');p.add_argument('--port',type=int);p.add_argument('--host')
    a=p.parse_args();need(os.geteuid()==0,'请以 root 运行');need(sys.version_info>=(3,9),'需要 Python 3.9 或更新版本')
    if a.update and a.maintenance_config=='/etc/astriva/maintenance.json' and not Path(a.maintenance_config).exists() and Path('/etc/yjunit/maintenance.json').exists():
        a.maintenance_config='/etc/yjunit/maintenance.json';a.maintenance_service='yjunit-maintenance.service'
    install_options=['mode','site_name','admin_email','password_file','domain','port','host']
    need(not ((a.update or a.download_only) and any(getattr(a,k) is not None for k in install_options)),'更新/仅下载模式不能附带新安装参数')
    need(not a.check_only or (a.update and not a.download_only),'--check-only 须与 --update 一起使用，且不能与 --download-only 同用')
    arch={'x86_64':'amd64','aarch64':'arm64','arm64':'arm64'}.get(platform.machine());need(arch,'仅支持 Linux amd64 / arm64')
    destination=None;complete=False
    if a.download_only:
        destination=a.download_only.absolute();trusted(destination.parent,True);need(not destination.exists() and not destination.is_symlink(),'下载目录已经存在；请换一个新目录')
    elif not a.update:
        need(Path('/run/systemd/system').exists(),'一键安装需要正在运行的 systemd')
        distro=dict(line.split('=',1) for line in Path('/etc/os-release').read_text().splitlines() if '=' in line)
        ident,ver=[distro.get(k,'').strip('"') for k in ['ID','VERSION_ID']]
        need((ident=='debian' and ver in ('12','13')) or (ident=='ubuntu' and ver in ('22.04','24.04')),'一键安装支持 Debian 12/13、Ubuntu 22.04/24.04')
    current=None
    if a.update and not a.download_only:
        cfg,_=maintenance_context(a);current=run([cfg['binary'],'--version'],timeout=20).removeprefix('astriva ').removeprefix('yjunit ');version(current)
    # Credentials stay in this process. Install helpers receive only clean_env().
    client=Client();release=client.release(a.version);target=release['tag_name']
    if current:
        print('当前主控 v'+current+'；目标 '+target,flush=True)
        if version(target)==version(current):print('已是该版本，无需更新。');return
        need(version(target)>version(current),'拒绝降级；请使用匹配的数据库备份进行专门恢复')
        if a.check_only:print('有可用新版本；去掉 --check-only 后运行以下载并更新。');return
    if destination:destination.mkdir(mode=0o700)
    try:
        with tempfile.TemporaryDirectory(prefix='.astriva-install-',dir=destination) as folder:
            stage=Path(folder);root,components=download(client,release,stage,arch)
            for k in TOKEN_KEYS:os.environ.pop(k,None)
            if destination:
                for item in list(stage.iterdir()):item.rename(destination/item.name)
                complete=True;print('下载校验完成：'+str(destination));return
            if a.update:update(a,root,components,release,current)
            else:
                cmd=[sys.executable,str(root/'deploy/install.py'),'--bundle',str(root)]
                for k in install_options:
                    value=getattr(a,k)
                    if value is not None:cmd+=['--'+k.replace('_','-'),str(value)]
                print('开始运行已验证的官方二进制安装器。',flush=True)
                result=subprocess.run(cmd,env=clean_env());need(result.returncode==0,'安装未完成，请按上面的安装日志提示处理后重试')
    finally:
        if destination and not complete:
            with contextlib.suppress(OSError):destination.rmdir()

def interrupted(signum,frame):raise KeyboardInterrupt()
if __name__=='__main__':
    signal.signal(signal.SIGTERM,interrupted)
    try:main()
    except KeyboardInterrupt:print('操作被中断；若更新已经开始，维护服务将按任务记录恢复，请检查其状态。',file=sys.stderr);sys.exit(130)
    except Failure as e:print('未完成：'+str(e),file=sys.stderr);sys.exit(1)
    except Exception:print('未完成：输入、下载内容或本机环境异常；未输出令牌、下载签名地址或数据库凭据。',file=sys.stderr);sys.exit(1)

ASTRIVA_INSTALL_PY
