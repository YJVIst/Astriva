#!/usr/bin/env python3
"""Install into a chosen root-owned directory; keep secrets inaccessible to Nginx.
Baota reuses the supplied database and site. Generic mode provisions only missing
system packages and creates a dedicated database. Existing installations require
explicit migration and are snapshotted before their services are switched.
"""
import argparse,fcntl,hashlib,importlib.util,ipaddress,json,os,pathlib,pwd,re,secrets,shutil,socket,subprocess,sys,tempfile,time,urllib.parse,urllib.request
P=pathlib.Path
HERE=P(__file__).resolve().parent

def module(name,file):
 spec=importlib.util.spec_from_file_location(name,HERE/file);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m
legacy=module('installer','install.py')
maintenance=module('maintenance','maintenance.py')
REGISTRY=P('/etc/astriva/directory.json')
MAINT=P('/etc/astriva/maintenance.json')
UNIT=P('/etc/systemd/system/astriva.service')
LOG=None


def require(ok,message):
 if not ok:raise RuntimeError(message)

def run(args,**kwargs):
 # Do not expose stdin, environment, DSNs, or command output containing secrets.
 result=legacy.run_process([str(x) for x in args],capture_output=True,timeout=kwargs.pop('timeout',180),**kwargs)
 if LOG:
  with open(LOG,'a',encoding='utf-8') as log:log.write(result.stdout+result.stderr)
 require(result.returncode==0,'命令失败：'+P(str(args[0])).name+'；请检查本机服务日志和输入配置')
 return result.stdout.strip()

def private_json(path,data):legacy.atomic(path,json.dumps(data,ensure_ascii=False,indent=2)+'\n')
def read_env(path):return dict(l.split('=',1) for l in legacy.read_utf8(path).splitlines() if l and not l.startswith('#') and '=' in l)
def write_env(path,env):
 require(all(re.fullmatch('[A-Z][A-Z0-9_]*',k) and not any(c in str(v) for c in '\r\n\x00') for k,v in env.items()),'环境配置包含不安全字符')
 legacy.atomic(path,''.join(k+'='+str(v)+'\n' for k,v in env.items()))
def safe_path(path):
 value=str(path)
 require(path.is_absolute() and not any(ord(c)<32 or c in '%"\'\\:' for c in value),'目录须为绝对路径，不能包含控制字符、引号、冒号、反斜线或百分号')
 require(not path.is_symlink() and '..' not in path.parts,'安装目录不能是软链接或包含上级路径跳转')
 for parent in path.parents:
  require(not parent.is_symlink() and parent.is_dir() and parent.stat().st_uid==0 and parent.stat().st_mode&0o022==0,'上级目录须由 root 所有且不可被其他用户写入：'+str(parent))
 return path

def quote(path):return '"'+str(path)+'"'

def verify_bundle(root):
 m=json.loads(legacy.read_utf8(root/'release.json'));require(m['arch']==maintenance.arch(),'安装包架构不匹配')
 require(isinstance(m['files'],dict) and 'bin/astriva' in m['files'],'发布清单缺少主控文件')
 for name,digest in m['files'].items():
  rel=pathlib.PurePosixPath(name);require(not rel.is_absolute() and '..' not in rel.parts,'发布清单路径无效')
  p=root/name;require(p.resolve().is_relative_to(root.resolve()) and p.is_file() and not p.is_symlink() and maintenance.digest(p)==digest,'发布包校验失败：'+name)
 return m

def freeze_bundle(root,manifest,dest):
 # An upload may initially belong to the web-server user. Execute helpers only
 # from a private root-owned, reverified copy; never from mutable upload files.
 dest.mkdir(mode=0o700)
 # Node artifacts are independently distributed; retain the empty legacy path
 # required by existing custom-directory units and rollback snapshots.
 (dest/'releases').mkdir(mode=0o755)
 for name,digest in manifest['files'].items():
  src=root/name;target=dest/name;target.parent.mkdir(parents=True,exist_ok=True)
  mode=0o755 if src.stat().st_mode&0o111 else 0o644
  copy_file(src,target,mode);require(maintenance.digest(target)==digest,'安装包在复制时发生变化')
  os.chown(src,0,0);src.chmod(mode)
  for parent in src.parents:
   if parent==root or parent.is_relative_to(root):os.chown(parent,0,0);parent.chmod(parent.stat().st_mode&0o755)
   else:break
 private_json(dest/'release.json',manifest)
 return dest

def apt_missing(packages):
 missing=[]
 for name in packages:
  binary={'curl':'curl','openssl':'openssl','nginx':'nginx','certbot':'certbot'}.get(name)
  if (binary and shutil.which(binary)) or (name=='ca-certificates' and P('/etc/ssl/certs/ca-certificates.crt').is_file()):continue
  p=legacy.run_process(['dpkg-query','-W','-f=${Status}',name],capture_output=True)
  if p.returncode or p.stdout!='install ok installed':missing.append(name)
 if missing:
  print('安装缺少的系统组件：'+', '.join(missing),flush=True)
  env={**os.environ,'DEBIAN_FRONTEND':'noninteractive'}
  run(['apt-get','update','-qq'],env=env,timeout=600);run(['apt-get','install','-y',*missing],env=env,timeout=1200)

def inferred_site(directory):
 candidates=[]
 for p in P('/www/server/panel/vhost/nginx').glob('*.conf'):
  # Read-only discovery: non-UTF-8 comments in another site's file must not
  # abort installation. Surrogateescape preserves bytes; never rewrite it.
  text=p.read_bytes().decode('utf-8',errors='surrogateescape');root=re.search(r'\broot\s+([^;]+);',text);names=re.search(r'\bserver_name\s+([^;]+);',text)
  if root and names:
   site=P(root[1].strip().strip('"\''))
   if directory==site or directory.is_relative_to(site):
    domain=names[1].split()[0]
    if re.fullmatch(r'[a-zA-Z0-9.-]+',domain):candidates.append((len(str(site)),domain,'https' if re.search(r'listen\s+[^;]*443',text) else 'http'))
 return max(candidates)[1:] if candidates else ('','https')

def hostname(value):
 require(isinstance(value,str) and len(value)<=253 and value and not any(c.isspace() or c in '/@?#' for c in value),'数据库主机地址无效；地址、端口请分开填写')
 try:ipaddress.ip_address(value)
 except ValueError:require(all(re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?',x) for x in value.split('.')),'主机名无效')
 return value

def settings(args,directory):
 if args.answers_file:
  st=args.answers_file.stat();require(st.st_uid==0 and st.st_mode&0o077==0,'应答文件须 root 所有、权限 600')
  s=json.loads(legacy.read_utf8(args.answers_file))
 else:
  mode=args.mode
  if mode=='generic':
   mode={'1':'panel','2':'https'}.get(legacy.prompt('1. 仅面板；2. 面板 + Nginx + HTTPS','1'));require(mode,'安装方式无效')
  s={'mode':mode,'site':legacy.prompt('站点名称','Astriva'),'email':legacy.prompt('管理员邮箱'),'password':legacy.prompt('管理员密码（12–128 字节）',secret=True)}
  require(s['password']==legacy.prompt('再次输入管理员密码',secret=True),'两次密码不同')
  if mode=='baota':
   domain,scheme=inferred_site(directory)
   s['domain']=domain or legacy.prompt('站点已绑定的域名');s['scheme']=scheme
   s['db_host']=legacy.prompt('PostgreSQL 连接地址','127.0.0.1');s['db_port']=int(legacy.prompt('PostgreSQL 端口','5432'))
   s['db_name']=legacy.prompt('数据库名','astriva');s['db_user']=legacy.prompt('数据库用户名','astriva');s['db_password']=legacy.prompt('数据库密码',secret=True)
   s['sslmode']=legacy.prompt('数据库 TLS 模式（本机 prefer，远程建议 verify-full）','prefer')
  elif mode=='https':s['domain']=legacy.prompt('已解析到本机的域名')
  else:
   s['host']=legacy.public_ip();s['port']=int(legacy.prompt('Web 访问端口','18220'))
 s.setdefault('mode',args.mode);require(s['mode'] in ['panel','https','baota'],'安装方式无效')
 s['email']=s['email'].strip().lower();require(re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',s['email']) and len(s['email'])<=254,'管理员邮箱无效')
 require(2<=len(s['site'])<=32 and 12<=len(s['password'].encode())<=128,'站点名需 2–32 字；密码需 12–128 字节')
 require(all(isinstance(v,str) and not any(ord(c)<32 or ord(c)==127 for c in v) for v in [s['site'],s['email'],s['password']]),'输入包含控制字符')
 s.setdefault('port',18220);s['port']=int(s['port']);require(1024<=s['port']<=65535,'Web 端口无效')
 with socket.socket() as sock:sock.bind(('127.0.0.1',s['port']))
 if s['mode']!='panel':
  s['domain']=s['domain'].lower().strip();require('.' in s['domain'] and hostname(s['domain'])==s['domain'],'域名无效')
  try:ipaddress.ip_address(s['domain']);raise RuntimeError('请填写域名而非 IP')
  except ValueError:pass
  s.setdefault('scheme','https');require(s['scheme'] in ['http','https'],'站点协议无效');s['origin']=s['scheme']+'://'+s['domain']
 else:
  host=ipaddress.ip_address(s.get('host') or legacy.public_ip());s['origin']=f'http://{"["+str(host)+"]" if host.version==6 else host}:{s["port"]}'
 s['data_key']=secrets.token_hex(32);s['phase']='prepared';return s

def pg_connection(s,client):
 s['db_host']=hostname(s['db_host']);s['db_port']=int(s.get('db_port',5432));require(1<=s['db_port']<=65535,'数据库端口无效')
 for k in ['db_name','db_user']:require(re.fullmatch('[a-z][a-z0-9_]{0,62}',s[k]) and s[k] not in ['postgres','template0','template1'],'请使用独立的数据库名及用户，仅含小写字母、数字、下划线')
 require(s['db_password'] and not any(ord(c)<32 or ord(c)==127 for c in s['db_password']),'数据库密码不能为空或含控制字符')
 require(s.get('sslmode','prefer') in ['disable','allow','prefer','require','verify-ca','verify-full'],'数据库 TLS 模式无效')
 env={**os.environ,'PGHOST':s['db_host'],'PGPORT':str(s['db_port']),'PGUSER':s['db_user'],'PGDATABASE':s['db_name'],'PGPASSWORD':s['db_password'],'PGSSLMODE':s.get('sslmode','prefer'),'PGCONNECT_TIMEOUT':'10','LD_LIBRARY_PATH':str(client/'lib')}
 def sql(q):return run([client/'bin/psql','-X','-At','-v','ON_ERROR_STOP=1','-c',q],env=env)
 return env,sql

def database(s,args,private):
 if s['mode']=='baota':
  source=args.pg_root
  require(all((source/'bin'/x).is_file() for x in ['psql','pg_dump','pg_restore']),'请先在宝塔安装 PostgreSQL，或通过 --pg-root 指定已有客户端目录')
 else:
  require(not P('/www/server/panel').exists(),'检测到宝塔，请使用 install-baota.sh，避免安装第二套数据库')
  if not shutil.which('psql') or not shutil.which('pg_dump') or not shutil.which('pg_ctlcluster'):apt_missing(['postgresql','postgresql-client'])
  run(['systemctl','start','postgresql'])
  sql=lambda q:run(['runuser','-u','postgres','--','psql','-X','-At','-v','ON_ERROR_STOP=1','postgres'],input=q)
  if 'db_name' not in s:
   name='astriva'
   if sql("SELECT EXISTS(SELECT 1 FROM pg_database WHERE datname='astriva') OR EXISTS(SELECT 1 FROM pg_roles WHERE rolname='astriva')")=='t':name+='_'+secrets.token_hex(3)
   s.update(db_host='127.0.0.1',db_port=int(sql('SHOW port')),db_name=name,db_user=name,db_password=secrets.token_hex(24),sslmode='prefer')
   private_json(private/'state.json',s)
  name=s['db_name'];require(re.fullmatch('[a-z][a-z0-9_]{0,62}',name) and s['db_user']==name,'自动数据库名称无效')
  if sql(f"SELECT count(*) FROM pg_roles WHERE rolname='{name}'")=='0':sql(f"CREATE ROLE {name} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD '{s['db_password'].replace(chr(39),chr(39)*2)}'")
  if sql(f"SELECT count(*) FROM pg_database WHERE datname='{name}'")=='0':sql(f'CREATE DATABASE {name} OWNER {name}')
  major=sql('SHOW server_version_num');source=P('/usr/lib/postgresql')/str(int(major)//10000)
 client=private/'pgclient';module('pg_snapshot','snapshot-pg-client.py').snapshot(source,client)
 env,sql=pg_connection(s,client)
 require(sql('SELECT current_user')==s['db_user'],'数据库用户名或密码错误')
 wrong={**env,'PGPASSWORD':secrets.token_hex(32)}
 p=subprocess.run([client/'bin/psql','-X','-At','-c','SELECT 1'],env=wrong,capture_output=True,timeout=15)
 require(p.returncode!=0,'数据库错误密码仍可连接：请为此数据库用户启用密码认证，不能使用 trust')
 server=int(sql('SHOW server_version_num'))//10000
 for tool in ['psql','pg_dump','pg_restore']:
  match=re.search(r'PostgreSQL\) (\d+)',run([client/'bin'/tool,'--version'],env=env));require(match and int(match[1])>=server,'备份客户端低于数据库版本，请安装匹配的客户端')
 privileged=sql("SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls FROM pg_roles WHERE rolname=current_user")=='t'
 if privileged and s['mode']=='baota' and s['phase']=='prepared':
  require(sql("SELECT count(*) FROM pg_tables WHERE schemaname='public'")=='0' and sql("SELECT count(*) FROM pg_database WHERE datdba=(SELECT oid FROM pg_roles WHERE rolname=current_user)")=='1' and sql("SELECT count(*) FROM pg_auth_members WHERE member=(SELECT oid FROM pg_roles WHERE rolname=current_user)")=='0','已有或共享数据库用户权限过高，不自动修改')
  sql(f"ALTER ROLE {s['db_user']} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS")
 require(sql("SELECT NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls) AND NOT pg_has_role(current_user,'pg_execute_server_program','MEMBER') AND NOT pg_has_role(current_user,'pg_read_server_files','MEMBER') AND NOT pg_has_role(current_user,'pg_write_server_files','MEMBER') FROM pg_roles WHERE rolname=current_user")=='t','请使用专属非超级数据库用户，不可授予服务器文件/程序权限')
 require(sql("SELECT pg_get_userbyid(datdba)=current_user FROM pg_database WHERE datname=current_database()")=='t','数据库须由填写的专用用户所有')
 require(sql("SELECT has_schema_privilege(current_user,'public','CREATE')")=='t','数据库用户需要 public schema 的 CREATE 权限')
 if s['phase']=='prepared':require(sql("SELECT count(*) FROM pg_tables WHERE schemaname='public'")=='0','首次安装要求空数据库；已有实例请使用 --migrate-existing，不会重新初始化现有数据')
 s['phase']='database';private_json(private/'state.json',s)
 host='['+s['db_host']+']' if ':' in s['db_host'] else s['db_host']
 dsn=f"postgres://{urllib.parse.quote(s['db_user'],safe='')}:{urllib.parse.quote(s['db_password'],safe='')}@{host}:{s['db_port']}/{s['db_name']}?sslmode={s['sslmode']}"
 return client,dict(DATABASE_URL=dsn,ASTRIVA_DATA_KEY=s['data_key'],ASTRIVA_ORIGIN=s['origin'],ASTRIVA_LISTEN=('0.0.0.0' if s['mode']=='panel' else '127.0.0.1')+':'+str(s['port']),ASTRIVA_TRUST_PROXY='false' if s['mode']=='panel' else 'true',ASTRIVA_ALLOW_HTTP='true' if s['origin'].startswith('http:') else 'false')

def unit(private):
 # A private bind mount permits chosen paths below /root without opening /root
 # to the service user. Only binaries and public node artifacts are mounted.
 return f'''[Unit]
Description=Astriva directory deployment
After=network.target
RequiresMountsFor={quote(private)}
[Service]
User=astriva
Group=astriva
EnvironmentFile={private/'astriva.env'}
RuntimeDirectory=astriva-app
RuntimeDirectoryMode=0750
BindReadOnlyPaths={quote(private/'bin')}:/run/astriva-app/bin {quote(private/'releases')}:/run/astriva-app/releases
ExecStart=/run/astriva-app/bin/astriva serve
Restart=on-failure
RestartSec=3
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=tmpfs
PrivateTmp=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
MemoryHigh=40%
MemoryMax=50%
TasksMax=4096
LimitNOFILE=131072
[Install]
WantedBy=multi-user.target
'''

def snippet(port):
 return legacy.read_utf8(HERE/'baota-proxy.conf.example').replace('18220',str(port)).replace('# Paste INSIDE the existing site\'s server { ... } block in Baota → Website → Settings → Configuration.','# 宝塔 → 网站 → 设置 → 伪静态：粘贴本文件全部内容。无需另建反向代理项目。')

def health(port):
 for _ in range(60):
  try:
   with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/health',timeout=2) as r:
    if r.status==200:return json.load(r)
  except Exception:time.sleep(.5)
 raise RuntimeError('服务健康检查失败，请查看 journalctl -u astriva')

def copy_file(src,dst,mode=0o600):
 src=P(src);dst=P(dst)
 dst.parent.mkdir(parents=True,exist_ok=True);tmp=dst.with_name(dst.name+'.next');require(not tmp.is_symlink() and not dst.is_symlink(),'目标文件不能是软链接')
 shutil.copyfile(src,tmp);os.chmod(tmp,mode);os.replace(tmp,dst)

def show(s,private):
 e=read_env(private/'astriva.env');u=urllib.parse.urlsplit(e['DATABASE_URL'])
 text=f"Astriva 目录部署信息（仅 root 可读；初始密码不会随以后改密而更新）\n访问地址：{e['ASTRIVA_ORIGIN']}/login\n程序目录：{private.parent}\n管理员邮箱：{s.get('email','保留原管理员账户')}\n管理员密码：{s.get('password','保持原密码，迁移不重置')}\n数据库地址：{u.hostname}:{u.port or 5432}\n数据库名：{urllib.parse.unquote(u.path[1:])}\n数据库用户：{urllib.parse.unquote(u.username)}\n数据库密码：{urllib.parse.unquote(u.password)}\n环境文件：{private/'astriva.env'}\nRust 端口：{s['port']}\n维护：systemctl status astriva astriva-maintenance\n"
 if s['mode']=='baota':text+=f"宝塔伪静态文件：{private.parent/'宝塔伪静态.conf'}\n证书继续由宝塔管理。无需创建额外反向代理项目。\n"
 legacy.atomic(private/'安装信息.txt',text);print(text,flush=True)

def main():
 require(not P('/etc/yjunit/maintenance.json').exists(),'检测到旧版安装，请通过原面板更新并自动迁移到 Astriva 后再运行目录部署')
 global LOG,HERE
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('--directory',type=P,default=HERE.parent);p.add_argument('--bundle',type=P,default=HERE.parent);p.add_argument('--mode',choices=['baota','generic','panel','https'],default='generic');p.add_argument('--answers-file',type=P);p.add_argument('--pg-root',type=P,default=P('/www/server/pgsql'));p.add_argument('--migrate-existing',action='store_true');p.add_argument('--show',action='store_true');args=p.parse_args()
 require(os.geteuid()==0,'请使用 root 终端');require(P('/run/systemd/system').exists(),'需要正在运行的 systemd');os.umask(0o077)
 if not args.show:legacy.check_community_installation()
 directory=safe_path(args.directory.absolute());require(directory.exists() and directory.is_dir(),'请先创建并进入独立的安装目录')
 if REGISTRY.exists() and not args.migrate_existing:require(P(json.loads(legacy.read_utf8(REGISTRY))['directory'])==directory,'已有其他目录部署；请使用原目录')
 # Claim only the selected app/site directory, never recursively change its files.
 os.chown(directory,0,0);directory.chmod(directory.stat().st_mode&0o755)
 private=directory/'.astriva';require(not private.is_symlink(),'私有目录不能是软链接');require(not private.exists() or (private.stat().st_uid==0 and private.stat().st_mode&0o077==0),'现有 .astriva 必须 root 所有且权限 700，请检查目录来源');private.mkdir(mode=0o700,exist_ok=True);os.chown(private,0,0);private.chmod(0o700)
 LOG=private/'install.log'
 lock=P('/run/astriva-directory-install.lock')
 with open(lock,'w') as f:
  fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
  if REGISTRY.exists() and not args.migrate_existing:require(P(json.loads(legacy.read_utf8(REGISTRY))['directory'])==directory,'已有其他目录部署；请使用原目录，不会覆盖其他实例')
  state=private/'state.json'
  if args.show:show(json.loads(legacy.read_utf8(state)),private);return
  if state.exists():
   s=json.loads(legacy.read_utf8(state))
   if s.get('phase')=='ready':
    health(s['port']);require(subprocess.run(['systemctl','is-active','--quiet','astriva-maintenance']).returncode==0,'维护服务未运行，请先修复服务');show(s,private);return
  else:
   require(args.migrate_existing or not MAINT.exists(),'发现现有主控；迁移请明确使用 --migrate-existing，将保留数据库与密钥')
   s=None
  with tempfile.TemporaryDirectory(prefix='bundle-',dir=private) as tmp:
   if (args.bundle/'release.json').is_file():bundle=args.bundle.resolve()
   else:
    tag=json.loads(legacy.read_utf8(args.bundle/'components.json'))['version']
    print('正在获取同版本二进制安装包 '+tag,flush=True)
    target=P(tmp)/'download'
    command=['bash',args.bundle/'install.sh','--download-only',target,'--version',tag]
    subprocess.run(command,check=True)
    bundle=target/'Astriva'
   manifest=verify_bundle(bundle)
   bundle=freeze_bundle(bundle,manifest,P(tmp)/'verified')
   require(maintenance.command_version(bundle/'bin/astriva')==manifest['version'].lstrip('v'),'程序版本与发布清单不符')
   HERE=bundle/'deploy'
   if args.migrate_existing:migrate(args,private,bundle,manifest);return
   if s is None:s=settings(args,directory);private_json(state,s)
   if s['mode']!='baota':
    require(shutil.which('apt-get'),'通用自动依赖安装目前支持 Debian/Ubuntu');apt_missing(['ca-certificates','openssl','curl'])
   client,e=database(s,args,private)
   deploy(s,private,bundle,e,client,initialize=True)
   if s['mode']=='https':
    apt_missing(['nginx','certbot']);legacy.https(s)
   s.update(phase='ready',version=manifest['version']);private_json(state,s);private_json(REGISTRY,{'directory':str(directory),'mode':s['mode']});show(s,private)

def deploy(s,private,bundle,e,client,initialize,before_start=None):
 if subprocess.run(['id','-u','astriva'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode:run(['useradd','--system','--user-group','--home-dir','/var/lib/astriva','--shell','/usr/sbin/nologin','astriva'])
 for sub in ['bin','releases']:
  dst=private/sub;dst.mkdir(exist_ok=True);dst.chmod(0o755)
 for src in (bundle/'releases').iterdir():
  if src.is_file():copy_file(src,private/'releases'/src.name,0o755 if '-linux-' in src.name else 0o644)
 copy_file(bundle/'bin/astriva',private/'bin/astriva',0o755)
 e={**e,'ASTRIVA_RELEASE_DIR':'/run/astriva-app/releases'};write_env(private/'astriva.env',e)
 legacy.atomic(UNIT,unit(private),0o644);run(['systemctl','daemon-reload'])
 if initialize and not (private/'管理员登录信息.txt').exists():
  run([private/'bin/astriva','init-admin','--email',s['email'],'--site-name',s['site'],'--password-stdin','--credentials',private/'管理员登录信息.txt'],input=s['password']+'\n',env={**os.environ,**e})
 maint=private/'maintenance';maint.mkdir(mode=0o700,exist_ok=True)
 run([sys.executable,HERE/'configure-maintenance.py','--role','controller','--binary',private/'bin/astriva','--env',private/'astriva.env','--releases',private/'releases','--data',maint,'--pg-client-dir',client])
 legacy.atomic(private.parent/'宝塔伪静态.conf',snippet(s['port']),0o644)
 if before_start:before_start()
 run(['systemctl','enable','astriva']);run(['systemctl','restart','astriva']);health(s['port'])


def database_fingerprint(client,env):
 def sql(q):return run([client/'bin/psql','-X','-At','-v','ON_ERROR_STOP=1','-c',q],env=env)
 tables=json.loads(sql("SELECT coalesce(json_agg(tablename ORDER BY tablename),'[]') FROM pg_tables WHERE schemaname='public'"));result={}
 for name in tables:
  quoted='"'+name.replace('"','""')+'"'
  query=f"COPY (SELECT row_to_json(t)::text AS v FROM public.{quoted} t ORDER BY row_to_json(t)::text COLLATE \"C\") TO STDOUT"
  h=hashlib.sha256();count=0
  with tempfile.TemporaryFile() as errors:
   proc=subprocess.Popen([str(client/'bin/psql'),'-X','-q','-v','ON_ERROR_STOP=1','-c',query],env={**env,'PGOPTIONS':'-c statement_timeout=1800000'},stdout=subprocess.PIPE,stderr=errors)
   try:
    while chunk:=proc.stdout.read(1024*1024):h.update(chunk);count+=chunk.count(b'\n')
    require(proc.wait(timeout=30)==0,'数据库逐表校验失败')
   finally:
    proc.stdout.close()
    if proc.poll() is None:proc.kill();proc.wait()
  result[name]={'count':count,'sha256':h.hexdigest()}

 return result

def migrate(args,private,bundle,manifest):
 require(MAINT.exists(),'没有可迁移的维护配置');old=json.loads(legacy.read_utf8(MAINT));require(old['role']=='controller' and old['service']=='astriva.service','只支持迁移默认主控服务')
 require(not P(old['binary']).resolve().is_relative_to(private),'已经位于此目录；请正常运行安装脚本')
 require(not private.is_relative_to(P(old['data'])) and not P(old['data']).is_relative_to(private),'新目录不能与旧维护目录重叠')
 require(maintenance.version(manifest['version'])>=maintenance.version(maintenance.command_version(old['binary'])),'不能迁移到旧版本')
 for job in P(old['data']).glob('jobs/*.json'):require(json.loads(legacy.read_utf8(job)).get('state') not in ['pending','running'],'存在进行中的维护任务，请完成后重试')
 e=read_env(old['env']);require(re.fullmatch('[a-fA-F0-9]{64}',e.get('ASTRIVA_DATA_KEY','')),'现有数据密钥无效')
 port=int(e['ASTRIVA_LISTEN'].rsplit(':',1)[1]);s={'mode':'baota' if args.mode=='baota' else ('https' if e['ASTRIVA_ORIGIN'].startswith('https:') else 'panel'),'port':port,'origin':e['ASTRIVA_ORIGIN'],'phase':'migration'}
 backup=private/'migration-backup';require(not backup.exists(),'已有迁移快照；请先核对上次迁移记录，不会覆盖备份');backup.mkdir(mode=0o700)
 # Prepare the snapshot while the old controller is still available.
 for src,name in [(MAINT,'maintenance.json'),(P(old['env']),'astriva.env'),(UNIT,'astriva.service')]:copy_file(src,backup/name)
 drop=P('/etc/systemd/system/astriva.service.d');shutil.copytree(drop,backup/'service.d') if drop.exists() else None
 shutil.copytree('/usr/local/lib/astriva-maintenance',backup/'worker')
 copy_file('/etc/systemd/system/astriva-maintenance.service',backup/'maintenance.service')
 old_client=P(old.get('pg_client_dir','/usr'));client=private/'pgclient'
 if 'pg_client_dir' in old:shutil.copytree(old_client,client)
 else:
  u=urllib.parse.urlsplit(e['DATABASE_URL']);env=maintenance.database_env(e);major=int(run(['psql','-X','-At','-c','SHOW server_version_num'],env=env))//10000
  module('pg_snapshot','snapshot-pg-client.py').snapshot(P('/usr/lib/postgresql')/str(major),client)
 env=maintenance.database_env(e);env.update(LD_LIBRARY_PATH=str(client/'lib'))
 print('迁移预检完成，正在短暂停止主控、保存一致性快照并切换目录。',flush=True)
 run(['systemctl','stop','astriva'])
 snapshot_ready=False;mutation_started=False
 try:
  for job in P(old['data']).glob('jobs/*.json'):require(json.loads(legacy.read_utf8(job)).get('state') not in ['pending','running'],'维护任务刚刚启动，已取消迁移')
  run(['systemctl','stop','astriva-maintenance'])
  run([client/'bin/pg_dump','--format=custom','--no-owner','--no-acl','--schema=public','--file',backup/'database.dump'],env=env,timeout=1800)
  run([client/'bin/pg_restore','--list',backup/'database.dump'],env=env)
  snapshot_ready=True
  before=database_fingerprint(client,env);private_json(backup/'table-fingerprints.json',before)
  def check_preserved():
   after=database_fingerprint(client,env);require(after==before,'数据库在切换前发生意外变化，正在回退')
   private_json(private/'迁移核验.json',{'database_unchanged_before_start':True,'tables':len(before),'counts':{k:v['count'] for k,v in before.items()}})
  shutil.copytree(old['data'],private/'maintenance')
  mutation_started=True
  deploy(s,private,bundle,e,client,initialize=False,before_start=check_preserved)
  private_json(private/'state.json',{**s,'phase':'ready','version':manifest['version'],'migrated_from':old['binary']})
  private_json(REGISTRY,{'directory':str(private.parent),'mode':s['mode']})
 except BaseException:
  subprocess.run(['systemctl','stop','astriva-maintenance','astriva'],capture_output=True)
  copy_file(backup/'astriva.service',UNIT,0o644);copy_file(backup/'maintenance.json',MAINT)
  copy_file(backup/'maintenance.service','/etc/systemd/system/astriva-maintenance.service',0o644)
  shutil.copytree(backup/'worker','/usr/local/lib/astriva-maintenance',dirs_exist_ok=True)
  if (backup/'service.d').exists():shutil.copytree(backup/'service.d',drop,dirs_exist_ok=True)
  else:(drop/'maintenance.conf').unlink(missing_ok=True)
  if snapshot_ready and mutation_started:run([client/'bin/pg_restore','--clean','--if-exists','--no-owner','--no-privileges','--single-transaction','--exit-on-error','--dbname',env['PGDATABASE'],backup/'database.dump'],env=env,timeout=1800)
  run(['systemctl','daemon-reload']);run(['systemctl','start','astriva']);run(['systemctl','start','astriva-maintenance']);raise
 show(json.loads(legacy.read_utf8(private/'state.json')),private)
 print('迁移备份保留于 '+str(backup)+'；原程序和原环境文件仍保留。',flush=True)

if __name__=='__main__':
 try:main()
 except (Exception,KeyboardInterrupt) as e:print('未完成：'+str(e),file=sys.stderr);sys.exit(1)
