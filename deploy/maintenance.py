#!/usr/bin/env python3
"""Root-owned maintenance service. The web process never receives root privileges.
Only the fixed YJVIst/Astriva GitHub releases are executable update sources.
All operation state lives outside PostgreSQL so a restore cannot erase its own journal.
"""
import errno,stat,sys,argparse,contextlib,datetime,fcntl,hashlib,http.server,json,os,pathlib,re,shutil,socket,socketserver,subprocess,tarfile,tempfile,threading,time,traceback,urllib.request,urllib.parse,uuid
VERSION='0.14.4'
EDITION='community'
REPO='YJVIst/Astriva'
NODE_REPO='YJVIst/Astriva-node'
MAX_UPLOAD=2*1024**3
CHUNK=256*1024
P=pathlib.Path
LOCK=threading.Lock()
CFG={};ROOT=None;CACHE={}
class Failure(Exception):pass

def require(ok,message):
 if not ok:raise Failure(message)
def now():return datetime.datetime.now(datetime.timezone.utc).isoformat()
def atomic(path,data,mode=0o600):
 path=P(path);tmp=path.with_name(path.name+'.next')
 with open(tmp,'wb') as f:os.chmod(tmp,mode);f.write(data);f.flush();os.fsync(f.fileno())
 os.replace(tmp,path)
 fd=os.open(path.parent,os.O_RDONLY);os.fsync(fd);os.close(fd)
def save(path,v):atomic(path,json.dumps(v,ensure_ascii=False).encode())
def identifier(v):
 require(isinstance(v,str) and re.fullmatch(r'[a-f0-9]{32}',v),'无效任务编号');return v
def version(v):
 m=re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)',v);require(m,'无效版本号');return tuple(map(int,m.groups()))
def arch():
 a=os.uname().machine;require(a in ['x86_64','aarch64','arm64'],'仅支持 amd64 / arm64');return 'amd64' if a=='x86_64' else 'arm64'
def run(args,env=None,data=None,timeout=180):
 p=subprocess.run(args,input=data,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=env,timeout=timeout)
 if p.returncode and ROOT:
  with open(ROOT/'maintenance.log','ab') as log:os.chmod(ROOT/'maintenance.log',0o600);log.write((now()+' '+P(args[0]).name+'\n').encode()+p.stderr[-8192:])
 require(p.returncode==0,'命令执行失败：'+P(args[0]).name+'（详细信息仅保留在本机维护日志）')
 return p.stdout

def canonical_environment(result):
 for key,value in list(result.items()):
  if key.startswith("YJUNIT_"):result.setdefault("ASTRIVA_"+key[7:],value)
 return result

def environment():
 result={}
 for line in P(CFG['env']).read_text().splitlines():
  if line and not line.lstrip().startswith('#') and '=' in line:
   k,v=line.split('=',1);result[k]=v.strip().strip('"').strip("'")
 result=canonical_environment(result)
 require('DATABASE_URL' in result and re.fullmatch('[a-fA-F0-9]{64}',result.get('ASTRIVA_DATA_KEY','')),'环境文件缺少数据库连接或数据密钥');return result

def database_env(e):
 u=urllib.parse.urlsplit(e['DATABASE_URL']);require(u.scheme in ['postgres','postgresql'],'需要 PostgreSQL URL')
 d={**os.environ,'PGHOST':urllib.parse.unquote(u.hostname or ''),'PGPORT':str(u.port or 5432),'PGUSER':urllib.parse.unquote(u.username or ''),'PGPASSWORD':urllib.parse.unquote(u.password or ''),'PGDATABASE':urllib.parse.unquote(u.path.lstrip('/')),'PGCONNECT_TIMEOUT':'15'}
 for k,v in urllib.parse.parse_qsl(u.query):
  if k in ['sslmode','sslrootcert','sslcert','sslkey']:d['PG'+k.upper()]=v
 return d

def sql(e,q):return run(['psql','-X','-At','-v','ON_ERROR_STOP=1','-c',q],env=database_env(e)).decode().strip()
def preflight():
 require(shutil.which('pg_dump') and shutil.which('pg_restore') and shutil.which('psql'),'请安装与 PostgreSQL 服务端兼容的客户端工具')
 e=environment()
 server=int(sql(e,'SHOW server_version_num'))//10000
 clients=[]
 for tool in ['psql','pg_dump','pg_restore']:
  match=re.search(r'PostgreSQL\) (\d+)',run([tool,'--version']).decode())
  require(match,'无法识别 PostgreSQL 客户端版本：'+tool);clients.append(int(match.group(1)))
 require(len(set(clients))==1 and clients[0]>=server,'PostgreSQL 客户端版本不兼容；请更新备份客户端后重试，尚未修改数据库')
 require(sql(e,"SELECT NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls) AND NOT pg_has_role(current_user,'pg_execute_server_program','MEMBER') AND NOT pg_has_role(current_user,'pg_read_server_files','MEMBER') AND NOT pg_has_role(current_user,'pg_write_server_files','MEMBER') FROM pg_roles WHERE rolname=current_user")=='t','数据库连接必须使用专属的非超级用户，不能授予服务器文件或程序执行权限')
 size=int(sql(e,'SELECT pg_database_size(current_database())'))
 require(shutil.disk_usage(ROOT).free>max(512*1024**2,size*4),'维护目录空间不足，至少需要数据库大小的四倍可用空间')
 return e

def command_version(binary,core=False):
 text=run([str(binary),'version' if core else '--version']).decode();m=re.search(r'\d+\.\d+\.\d+(?:-(?:astriva|yjunit)\.\d+)?',text);require(m,'无法识别程序版本');return m.group()
def safe_url(url):
 u=urllib.parse.urlsplit(url)
 return u.scheme=='https' and not u.username and not u.password and u.port in [None,443] and u.hostname in ['api.github.com','github.com','release-assets.githubusercontent.com','objects.githubusercontent.com']
class Redirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,req,fp,code,msg,headers,newurl):
  require(safe_url(newurl),'发布文件重定向地址不受信任')
  redirected=super().redirect_request(req,fp,code,msg,headers,newurl)
  if redirected:redirected.remove_header('Authorization')
  return redirected
def api_url(url):
 return any(url.startswith('https://api.github.com/repos/'+repo+'/') for repo in [REPO,NODE_REPO]) or url in ['https://api.github.com/repos/'+repo for repo in [REPO,NODE_REPO]]
def remote(url,limit,path=None,asset=False):
 require(safe_url(url),'更新源地址不受信任')
 headers={'User-Agent':'Astriva-Maintenance/'+VERSION,'Accept':'application/octet-stream' if asset else 'application/vnd.github+json'}
 if urllib.parse.urlsplit(url).hostname=='api.github.com':
  require(api_url(url),'GitHub API 不属于授权仓库')
  headers['X-GitHub-Api-Version']='2022-11-28'
 try:
  with urllib.request.build_opener(Redirect()).open(urllib.request.Request(url,headers=headers),timeout=45) as response:
   require(int(response.headers.get('Content-Length','0'))<=limit,'发布文件过大')
   if path:
    total=0
    with open(path,'xb') as f:
     os.chmod(path,0o600)
     while True:
      chunk=response.read(1024*1024)
      if not chunk:break
      total+=len(chunk);require(total<=limit,'发布文件过大');f.write(chunk)
    return
   data=response.read(limit+1);require(len(data)<=limit,'发布信息过大');return data
 except urllib.error.HTTPError as e:
  code=e.code;e.close();raise Failure('GitHub 下载失败（HTTP '+str(code)+'），请检查下载地址及网络') from None
 except (urllib.error.URLError,TimeoutError):raise Failure('GitHub 下载连接失败，请检查网络') from None

def asset_remote(a,limit,path=None):
 if CFG.get('role')=='agent':return remote(a['browser_download_url'],limit,path,asset=True)
 require(type(a.get('id')) is int and a['id']>0,'发布附件编号无效')
 u=a.get('url','');require(any(u=='https://api.github.com/repos/'+repo+'/releases/assets/'+str(a['id']) for repo in [REPO,NODE_REPO]),'发布附件仓库不匹配')
 return remote(u+'?nonce='+uuid.uuid4().hex,limit,path,asset=True)

def node_download_release(tag,architecture):
 require(architecture in ['amd64','arm64'],'节点架构无效')
 if tag:version(tag)
 r=release(tag or None,node=True)
 names=['components.json','SHA256SUMS',f"astriva-community-node-{r['version']}-linux-{architecture}.tar.gz"]
 assets={}
 for name in names:
  asset=r['assets'].get(name,{})
  url=f"https://github.com/{NODE_REPO}/releases/download/{r['version']}/{name}"
  require(asset.get('browser_download_url')==url,'节点发布附件地址不匹配')
  assets[name]={key:asset[key] for key in ('name','digest','size','browser_download_url')}
 return {**r,'assets':assets}

def release(tag=None,force=False,node=False):
 global CACHE
 if node and CFG.get('role')=='agent':
  return agent_request('release',{'version':tag or '','arch':arch()})
 cached=CACHE.get(node)
 if not tag and not force and cached and time.monotonic()-cached[0]<300:return cached[1]
 if tag:version(tag)
 try:v=json.loads(remote('https://api.github.com/repos/'+(NODE_REPO if node else REPO)+'/releases/'+('tags/'+tag if tag else 'latest'),1024*1024))
 except Exception as ex:raise Failure('无法检查 GitHub 发布版本，请稍后重试（可能为网络或 API 限流）') from ex
 require(not v.get('draft') and not v.get('prerelease'),'仅支持正式发布版本');version(v['tag_name'])
 files={a['name']:a for a in v['assets']};components={}
 if 'components.json' in files:
  components=json.loads(asset_remote(files['components.json'],65536));require(components.get('version')==v['tag_name'],'组件版本清单不匹配')
 require(components.get('edition')=='community','发行渠道不匹配')
 result={'version':v['tag_name'],'url':v['html_url'],'published_at':v['published_at'],'notes':(v.get('body') or '')[:12000],'components':components,'assets':files}
 if not tag:CACHE[node]=(time.monotonic(),result)
 return result

def digest(path):
 h=hashlib.sha256()
 with open(path,'rb') as f:
  while b:=f.read(1024*1024):h.update(b)
 return h.hexdigest()
def unpack(archive,dest,limit=1024**3):
 total=0;seen=set()
 with tarfile.open(archive,'r:*') as t:
  for m in t:
   rel=pathlib.PurePosixPath(m.name)
   require(not rel.is_absolute() and '..' not in rel.parts and (m.isfile() or m.isdir()) and m.name not in seen,'归档含不安全或重复路径')
   seen.add(m.name);total+=m.size;require(total<=limit and len(seen)<=20000,'归档超过解压限制')
   p=dest.joinpath(*rel.parts);require(p.resolve().is_relative_to(dest.resolve()),'归档路径越界')
   if m.isdir():p.mkdir(parents=True,exist_ok=True,mode=0o700)
   else:
    p.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    with open(p,'xb') as f:os.chmod(p,0o700 if m.mode&0o111 else 0o600);shutil.copyfileobj(t.extractfile(m),f)

def bundle(tag,directory,node=False):
 r=release(tag,node=node);name=f"{'astriva-community-node' if node else 'astriva-community'}-{tag}-linux-{arch()}.tar.gz";require(name in r['assets'] and 'SHA256SUMS' in r['assets'],'该版本没有本机架构的完整安装包')
 sums=asset_remote(r['assets']['SHA256SUMS'],65536).decode();expected=[line.split()[0] for line in sums.splitlines() if len(line.split())==2 and line.split()[1]==name];require(len(expected)==1 and re.fullmatch('[a-f0-9]{64}',expected[0]),'缺少有效的发布包校验值')
 a=r['assets'][name];require(a.get('digest')=='sha256:'+expected[0],'GitHub 与校验清单摘要不一致')
 target=directory/name;asset_remote(a,512*1024**2,target);require(digest(target)==expected[0],'发布包 SHA256 校验失败')
 unpack(target,directory/'unpacked');root=directory/'unpacked'/('Astriva-node' if node else 'Astriva');m=json.loads((root/'release.json').read_text());require(m['version']==tag and m['arch']==arch(),'安装包架构或版本不匹配')
 if node:require({str(p.relative_to(root)) for p in root.rglob('*') if p.is_file() and p.name!='release.json'}==set(m['files']),'节点安装包含未校验文件')
 for name,h in m['files'].items():
  p=root/name;require(p.resolve().is_relative_to(root.resolve()) and p.is_file() and digest(p)==h,'安装包文件校验失败')
 if node:require(command_version(root/'releases'/('astriva-agent-linux-'+arch()))==r['components']['agent'],'被控组件版本不一致')
 else:require(command_version(root/'bin/astriva')==tag[1:],'主控版本与发布标签不一致')
 return root,r

def service(action,name=None):run(['systemctl',action,name or CFG['service']],timeout=90)
def health(timeout=60):
 expected=command_version(CFG['binary'])
 end=time.monotonic()+timeout
 while time.monotonic()<end:
  try:
   with urllib.request.urlopen(CFG['health'],timeout=3) as r:
    body=json.load(r)
    if r.status==200 and body.get('version',expected)==expected:return
  except Exception:pass
  time.sleep(1)
 raise Failure('新版服务未通过健康检查')
def replace(src,dst,mode=0o755):
 dst=P(dst);tmp=dst.with_name(dst.name+'.astriva-next');shutil.copyfile(src,tmp);os.chmod(tmp,mode)
 with open(tmp,'rb') as f:os.fsync(f.fileno())
 os.replace(tmp,dst)
def dump(e,path):run(['pg_dump','--format=custom','--no-owner','--no-acl','--schema=public','--file',str(path)],env=database_env(e),timeout=1800);os.chmod(path,0o600)
def restore_dump(e,path):
 # Never feed an uploaded SQL script to psql. pg_restore uses a restricted DB role.
 run(['pg_restore','--list',str(path)],timeout=60)
 sql(e,'DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public;')
 run(['pg_restore','--clean','--if-exists','--no-owner','--no-privileges','--single-transaction','--exit-on-error','--dbname',database_env(e)['PGDATABASE'],str(path)],env=database_env(e),timeout=1800)
def revoke_restored_credentials(e):
 if sql(e,"SELECT to_regclass('public.site_domains') IS NOT NULL")=='t':sql(e,"UPDATE site_domains SET enabled=false,dns_ok=false,https_ok=false,checked_at=NULL,detail='恢复后请重新检查域名连接';")
 if sql(e,"SELECT to_regclass('public.server_retirements') IS NOT NULL")=='t':sql(e,"UPDATE server_retirements SET state='failed',message='数据库恢复后取消旧卸载任务',expires_at=now(),updated_at=now() WHERE state IN ('pending','running');")
 # Old backups predate password recovery. They must remain restorable.
 if sql(e,"SELECT to_regclass('public.password_recoveries') IS NOT NULL")=='t':sql(e,'DELETE FROM password_recoveries;')
 if sql(e,"SELECT to_regclass('public.email_logins') IS NOT NULL")=='t':sql(e,'DELETE FROM email_logins;')
 if sql(e,"SELECT to_regclass('public.telegram_bind_keys') IS NOT NULL")=='t':sql(e,"DELETE FROM telegram_bind_keys; DELETE FROM telegram_unlinks; UPDATE telegram_jobs SET status='cancelled' WHERE status IN ('pending','sending');")
 if sql(e,"SELECT to_regclass('public.image_captchas') IS NOT NULL")=='t':sql(e,'DELETE FROM image_captchas;')
 sql(e,"DELETE FROM sessions; DELETE FROM install_tickets; DELETE FROM email_changes; UPDATE mail_jobs SET status='failed',attempts=5 WHERE status IN ('pending','sending');")

def job_path(id):return ROOT/'jobs'/(identifier(id)+'.json')
def phase(j,text,percent):j.update(phase=text,progress=percent,updated_at=now());save(job_path(j['id']),j)
def snapshot(j,e):
 folder=ROOT/'rollback'/j['id'];folder.mkdir(mode=0o700)
 phase(j,'创建更新前回退快照',20);dump(e,folder/'database.dump');shutil.copyfile(CFG['env'],folder/'environment');shutil.copyfile(CFG['binary'],folder/'binary');os.chmod(folder/'binary',0o700)
 shutil.copytree(CFG['releases'],folder/'releases')
 j['rollback_ready']=True;save(job_path(j['id']),j);return folder

def rollback(j):
 folder=ROOT/'rollback'/j['id'];require(j.get('rollback_ready'),'没有完整的自动回退快照')
 phase(j,'正在回退到操作前状态',85);service('stop');replace(folder/'binary',CFG['binary']);replace(folder/'environment',CFG['env'],0o600)
 for p in P(CFG['releases']).iterdir():
  if p.is_file():p.unlink()
 for p in (folder/'releases').iterdir():replace(p,P(CFG['releases'])/p.name,0o755 if '-linux-' in p.name else 0o644)
 restore_dump(environment(),folder/'database.dump');service('start');health();j['rolled_back']=True

def crypto(input,output,password,decrypt=False):
 run([CFG['binary'],'backup-crypto','--input',str(input),'--output',str(output)]+(['--decrypt'] if decrypt else []),data=password.encode(),timeout=1800)
def export(j,args,e,work):
 phase(j,'导出 PostgreSQL 数据快照',20);dump(e,work/'database.dump')
 metadata={'format':1,'controller':command_version(CFG['binary']),'created_at':now(),'timezone':'Asia/Hong_Kong','postgres_major':int(sql(e,'SHOW server_version_num'))//10000,'environment':e,'dump_sha256':digest(work/'database.dump')}
 save(work/'metadata.json',metadata)
 with tarfile.open(work/'backup.tar','w') as t:
  for name in ['metadata.json','database.dump']:t.add(work/name,arcname=name)
 phase(j,'加密备份文件',70);crypto(work/'backup.tar',ROOT/'exports'/(j['id']+'.yjb'),args['backup_password']);j['download_id']=j['id'];j['size']=(ROOT/'exports'/(j['id']+'.yjb')).stat().st_size

def perform(j,args):
 restart=False
 time.sleep(2) # Let the initiating HTTP response deliver its monitor capability before stopping the panel.
 try:
  with tempfile.TemporaryDirectory(dir=ROOT/'work',prefix=j['id']+'-') as tmp:
   work=P(tmp);e=preflight();kind=j['kind']
   if kind=='backup':export(j,args,e,work)
   elif kind in ['update','restore']:
    if kind=='update':
     require(not brand_legacy(CFG),'Astriva 命名迁移尚未完成，请检查本机迁移记录并重试迁移；原服务和数据保留')
     phase(j,'下载并校验 GitHub 正式发布包',5);root,r=bundle(args['version'],work)
     require(version(r['version'])>version(command_version(CFG['binary'])),'只能升级到更高版本，不能重复安装或降级')
     require((root/'deploy/maintenance.py').is_file() and r['components'].get('maintenance_api')==1,'该版本不包含兼容维护服务')
    else:
     phase(j,'解密并校验备份',5);uploaded=ROOT/'uploads'/(identifier(args['upload_id'])+'.yjb');require(uploaded.is_file(),'上传文件不存在')
     require(shutil.disk_usage(ROOT).free>uploaded.stat().st_size*6+512*1024**2,'恢复所需磁盘空间不足')
     crypto(uploaded,work/'backup.tar',args['backup_password'],True);unpack(work/'backup.tar',work/'restore',MAX_UPLOAD*4)
     backup=work/'restore';require({p.name for p in backup.iterdir()}=={'metadata.json','database.dump'},'备份目录不完整')
     m=json.loads((backup/'metadata.json').read_text());m['environment']=canonical_environment(m.get('environment',{}));require(m.get('format')==1 and version(m['controller'])<=version(command_version(CFG['binary'])),'不支持来自较新版本的备份，请先升级主控')
     require(re.fullmatch('[a-fA-F0-9]{64}',m.get('environment',{}).get('ASTRIVA_DATA_KEY','')) and digest(backup/'database.dump')==m['dump_sha256'],'备份密钥或数据摘要无效')
     listing=run(['pg_restore','--list',str(backup/'database.dump')],env={**os.environ,'LC_ALL':'C'},timeout=60).decode()
     dumped=re.search(r'Dumped from database version: (\d+)',listing)
     backup_major=int(dumped.group(1)) if dumped else m.get('postgres_major')
     require(isinstance(backup_major,int) and backup_major<=int(sql(e,'SHOW server_version_num'))//10000,'备份来自更新的 PostgreSQL 主版本；请先升级目标数据库，尚未停止面板或修改数据')
    # Stop before the rollback dump so no committed request is lost on failure.
    phase(j,'停止主控并准备一致性回退快照',15);j['stopped']=True;save(job_path(j['id']),j);service('stop');snapshot(j,e)
    j['mutating']=True;phase(j,'应用更新' if kind=='update' else '恢复数据库与解密密钥',50)
    if kind=='update':
     replace(root/'bin/astriva',CFG['binary'])
     for p in (root/'releases').iterdir():replace(p,P(CFG['releases'])/p.name,0o755 if '-linux-' in p.name else 0o644)
    else:
     restore_dump(e,backup/'database.dump')
     lines=P(CFG['env']).read_text().splitlines();lines=[('ASTRIVA_DATA_KEY='+m['environment']['ASTRIVA_DATA_KEY']) if l.startswith(('ASTRIVA_DATA_KEY=','YJUNIT_DATA_KEY=')) else l for l in lines];atomic(CFG['env'],('\n'.join(lines)+'\n').encode())
     # Restored browser sessions and historical outbox must not be replayed.
     revoke_restored_credentials(e)
     if sql(e,"SELECT to_regclass('public.server_updates') IS NOT NULL")=='t':sql(e,"UPDATE server_updates SET state='failed',message='数据库恢复后取消旧更新任务' WHERE state IN ('pending','running')")
    phase(j,'重启主控并检查服务',75);service('start');health()
    if kind=='update':
     replace(root/'deploy/maintenance.py',P(__file__),0o755);restart=True
    j['verified']=True;save(job_path(j['id']),j)
   else:raise Failure('不支持的维护操作')
  j.update(state='succeeded',finished_at=now());phase(j,'操作完成',100)
 except Exception as ex:
  log_exception()
  # Never put command output, DSNs, environment values or passwords in a browser-visible error.
  message=str(ex) if isinstance(ex,Failure) else '维护操作失败，请检查本机维护服务日志'
  if j.get('mutating') and not j.get('verified'):
   try:rollback(j)
   except Exception:j['rollback_failed']=True;message+='；自动回退未完成，已保留快照，请联系服务器管理员'
  elif j.get('stopped') and not j.get('mutating'):
   try:service('start');health()
   except Exception:j['rollback_failed']=True
  j.update(state='failed',error=message,finished_at=now());phase(j,'已回退' if j.get('rolled_back') else '操作失败',100)
 finally:
  upload=args.get('upload_id')
  if upload:
   with contextlib.suppress(Exception):(ROOT/'uploads'/(identifier(upload)+'.yjb')).unlink(missing_ok=True)
  args.clear();LOCK.release()
 if restart:os._exit(0) # systemd Restart=always reloads the verified maintenance implementation.

def log_exception():
 with open(ROOT/'maintenance.log','a') as log:
  os.chmod(log.name,0o600);log.write(now()+'\n'+traceback.format_exc()[-8192:]+'\n')
def cleanup():
 # Preserve failed rollback snapshots; retain at least three successful snapshots.
 for folder in ['uploads','work']:
  for p in (ROOT/folder).iterdir():
   if time.time()-p.stat().st_mtime>86400:
    if p.is_dir():shutil.rmtree(p)
    else:p.unlink()
 snapshots=sorted((ROOT/'rollback').iterdir(),key=lambda p:p.stat().st_mtime,reverse=True)
 for p in snapshots[3:]:
  j=ROOT/'jobs'/(p.name+'.json')
  if j.exists() and json.loads(j.read_text()).get('state')=='succeeded' and time.time()-p.stat().st_mtime>7*86400:shutil.rmtree(p)

def recover():
 for p in (ROOT/'jobs').glob('*.json'):
  j=json.loads(p.read_text())
  if j['state']!='running':continue
  try:
   if j.get('verified'):j['state']='succeeded'
   else:
    if j.get('mutating'):rollback(j)
    elif j.get('stopped'):service('start');health()
    j.update(state='failed',error='维护进程中断，已恢复操作前状态')
  except Exception:j.update(state='failed',rollback_failed=True,error='中断恢复未完成，请联系服务器管理员；回退快照已保留')
  j['finished_at']=now();save(p,j)

def public_job(j):return {k:v for k,v in j.items() if k not in ['monitor_hash','mutating','stopped','verified','rollback_ready']}
def status():
 jobs=sorted([json.loads(p.read_text()) for p in (ROOT/'jobs').glob('*.json')],key=lambda j:j['created_at'],reverse=True)
 return {'repository':REPO,'node_repository':NODE_REPO,'ready':True,'version':VERSION,'current':command_version(CFG['binary']),'arch':arch(),'timezone':'Asia/Hong_Kong','max_upload':MAX_UPLOAD,'jobs':[public_job(j) for j in jobs[:30]],'backups':[{'id':p.stem,'size':p.stat().st_size,'created_at':datetime.datetime.fromtimestamp(p.stat().st_mtime,datetime.timezone.utc).isoformat()} for p in sorted((ROOT/'exports').glob('*.yjb'),key=lambda p:p.stat().st_mtime,reverse=True)]}
class Handler(http.server.BaseHTTPRequestHandler):
 def log_message(self,*args):pass
 def answer(self,code,v):
  data=json.dumps(v,ensure_ascii=False).encode();self.send_response(code);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
 def json_body(self):
  n=int(self.headers.get('Content-Length','0'));require(0<n<=65536,'请求大小无效');return json.loads(self.rfile.read(n))
 def do_GET(self):
  try:
   p=self.path.split('/')
   if self.path=='/status':return self.answer(200,status())
   if len(p)==3 and p[1]=='jobs':
    j=json.loads(job_path(p[2]).read_text());return self.answer(200,j)
   if len(p)==3 and p[1]=='download':
    f=ROOT/'exports'/(identifier(p[2])+'.yjb');require(f.is_file(),'备份不存在或已删除');self.send_response(200);self.send_header('Content-Length',str(f.stat().st_size));self.send_header('Content-Type','application/octet-stream');self.end_headers()
    with f.open('rb') as src:shutil.copyfileobj(src,self.wfile)
    return
   self.answer(404,{'error':'接口不存在'})
  except Exception as ex:self.answer(400,{'error':str(ex) if isinstance(ex,Failure) else '维护服务读取失败'})
 def do_POST(self):
  try:
   b=self.json_body()
   if self.path=='/node-release':return self.answer(200,node_download_release(b.get('version',''),b.get('arch')))
   if self.path in ['/check','/check-node']:
    r=release(force=True,node=self.path=='/check-node');return self.answer(200,{k:v for k,v in r.items() if k!='assets'})
   if self.path=='/upload':
    if not LOCK.locked():cleanup()
    require(len(list((ROOT/'uploads').glob('*.yjb')))<8,'暂存上传过多，请删除不再使用的上传')
    id=uuid.uuid4().hex;f=ROOT/'uploads'/(id+'.yjb');f.touch(mode=0o600);return self.answer(200,{'id':id,'chunk_size':CHUNK,'max_size':MAX_UPLOAD})
   if self.path=='/jobs':
    require(b.get('kind') in ['backup','restore','update'],'维护操作无效')
    if b['kind'] in ['backup','restore']:require(12<=len(b.get('backup_password','').encode())<=128,'备份密码须为 12–128 字节')
    if b['kind']=='update':version(b.get('version',''))
    if b['kind']=='restore':identifier(b.get('upload_id',''))
    require(re.fullmatch('[a-f0-9]{64}',b.get('monitor_hash','')),'任务查询密钥无效')
    require(LOCK.acquire(blocking=False),'已有维护任务正在执行')
    try:
     j={'id':uuid.uuid4().hex,'kind':b['kind'],'state':'running','phase':'准备维护任务','progress':0,'created_at':now(),'monitor_hash':b['monitor_hash']};save(job_path(j['id']),j)
     threading.Thread(target=perform,args=(j,b),daemon=True).start()
    except Exception:LOCK.release();raise
    return self.answer(200,public_job(j))
   self.answer(404,{'error':'接口不存在'})
  except Exception as ex:self.answer(400,{'error':str(ex) if isinstance(ex,Failure) else '维护服务请求失败'})
 def do_PUT(self):
  try:
   p=self.path.split('/');require(len(p)==4 and p[1]=='upload','上传路径无效');id=identifier(p[2]);offset=int(p[3]);n=int(self.headers.get('Content-Length','0'));require(0<n<=CHUNK and 0<=offset and offset+n<=MAX_UPLOAD,'上传分块大小无效')
   require(shutil.disk_usage(ROOT).free>max(512*1024**2,n*4),'维护目录空间不足')
   f=ROOT/'uploads'/(id+'.yjb');require(f.is_file(),'上传不存在')
   with f.open('r+b') as stream:
    fcntl.flock(stream,fcntl.LOCK_EX);stream.seek(0,2);size=stream.tell()
    body=self.rfile.read(n);require(len(body)==n,'上传中断')
    if size==offset:stream.write(body);stream.flush();os.fsync(stream.fileno())
    else:
     require(offset+n<=size,'上传偏移不一致');stream.seek(offset);require(stream.read(n)==body,'重复分块内容不同')
   self.answer(200,{'offset':offset+n})
  except Exception as ex:self.answer(400,{'error':str(ex) if isinstance(ex,Failure) else '上传失败'})
 def do_DELETE(self):
  try:
   p=self.path.split('/');require(len(p)==3 and p[1] in ['upload','download'],'删除路径无效');require(not LOCK.locked(),'维护任务正在执行');folder='uploads' if p[1]=='upload' else 'exports';(ROOT/folder/(identifier(p[2])+'.yjb')).unlink(missing_ok=True);self.answer(200,{'ok':True})
  except Exception as ex:self.answer(400,{'error':str(ex) if isinstance(ex,Failure) else '删除失败'})
class Server(socketserver.ThreadingMixIn,http.server.HTTPServer):
 address_family=socket.AF_UNIX
 daemon_threads=True
 def server_bind(self):
  socketserver.TCPServer.server_bind(self);self.server_name="localhost";self.server_port=0

# Brand migration deliberately does not rename database roles, databases or credentials.
def brand_legacy(cfg):
 return cfg.get('service') in ('yjunit.service','yjunit-agent.service')

def brand_plan(config):
 config=P(config);cfg=json.loads(config.read_text());require(brand_legacy(cfg),'该安装已使用 Astriva，或不是支持迁移的默认服务')
 controller=cfg['role']=='controller';old='yjunit' if controller else 'yjunit-agent';new=old.replace('yjunit','astriva')
 require(cfg['service']==old+'.service','服务与角色不一致')
 pairs=[('/etc/'+old,'/etc/'+new),('/usr/local/lib/'+old,'/usr/local/lib/'+new),('/var/lib/'+old,'/var/lib/'+new),('/var/lib/'+old+'-maintenance','/var/lib/'+new+'-maintenance')]
 if controller and P(cfg['env']).parent.name=='.yjunit':pairs.insert(0,(str(P(cfg['env']).parent),str(P(cfg['env']).parent.with_name('.astriva'))))
 mapping=pairs+[('/usr/local/lib/yjunit-maintenance','/usr/local/lib/astriva-maintenance'),('/run/yjunit-maintenance','/run/astriva-maintenance'),('/run/yjunit-app','/run/astriva-app')]
 def path(value):
  if not isinstance(value,str):return value
  for a,b in mapping:
   if value==a or value.startswith(a+'/'):value=b+value[len(a):];break
  p=P(value)
  if value.startswith('/') and p.name in ['yjunit','yjunit-agent','yjunit.env','managed-by-yjunit']:value=str(p.with_name(p.name.replace('yjunit','astriva')))
  return value
 wanted={k:path(v) for k,v in cfg.items()};wanted['service']=new+'.service'
 moves=[]
 for a,b in pairs:
  src,dst=P(a),P(b)
  if src.exists():
   require(not src.is_symlink() and src.is_dir(),'旧部署目录必须是真实目录')
   require(not dst.exists() and not dst.is_symlink(),'目标目录已存在，未覆盖：'+str(dst))
   require(src.stat().st_dev==dst.parent.stat().st_dev,'迁移目录必须位于相同文件系统')
   moves.append((src,dst))
 old_unit=old+'.service';old_worker='yjunit-maintenance.service' if controller else 'yjunit-agent-updater.service'
 units=[old_unit,old_worker]
 for name in units:
  p=P('/etc/systemd/system')/name;require(p.is_file() and not p.is_symlink(),'只迁移安装器管理的本机服务文件')
  dst=p.with_name(name.replace('yjunit','astriva'));require(not dst.exists() and not dst.is_symlink(),'目标服务已存在，未覆盖')
 # All files governing execution must be root-owned, with trusted parents.
 for p in [config,P(cfg['binary']),P(cfg['env'] if controller else cfg['agent_config'])]:
  require(p.is_file() and not p.is_symlink() and p.stat().st_uid==0 and p.stat().st_mode&0o022==0,'安装文件所有权或权限不安全')
  for parent in p.parents:require(not parent.is_symlink() and parent.stat().st_uid==0 and parent.stat().st_mode&0o022==0,'部署父目录权限不安全')
 return cfg,wanted,moves,mapping,units,old,new,path

def brand_migrate(config):
 import pwd,grp
 require(os.geteuid()==0,'目录迁移需要 root')
 gate=open('/run/astriva-brand-migration.lock','w');fcntl.flock(gate,fcntl.LOCK_EX|fcntl.LOCK_NB)
 cfg,wanted,moves,mapping,units,old,new,path=brand_plan(config)
 account=pwd.getpwnam(old)
 try:pwd.getpwnam(new);raise Failure('目标系统用户已存在，未覆盖')
 except KeyError:pass
 try:grp.getgrnam(new);raise Failure('目标系统组已存在，未覆盖')
 except KeyError:pass
 # Reject concurrent restore/update jobs; completed receipts remain with their data directory.
 data=P(cfg['data'])
 for f in list(data.glob('jobs/*.json'))+[data/name for name in ['current.json','agent-job.json'] if (data/name).exists()]:
  require(json.loads(f.read_text()).get('state') not in ['pending','running'],'请等待维护任务结束后再迁移')
 stamp=datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S')+'-'+uuid.uuid4().hex[:8]
 backup=P('/var/lib/astriva-migration')/stamp;backup.mkdir(parents=True,mode=0o700);backup.chmod(0o700)
 originals={};created=[];completed=[];user_changed=False;group_changed=False
 def remember(p):
  p=P(p)
  if str(p) not in originals:
   require(not p.is_symlink(),'不修改软链接配置')
   originals[str(p)]=(p.read_bytes(),p.stat().st_mode&0o777,p.stat().st_uid,p.stat().st_gid) if p.exists() else None
 def write(p,raw,mode=0o600):
  p=P(p);remember(p);p.parent.mkdir(parents=True,exist_ok=True);atomic(p,raw,mode)
 def unit_text(text):
  # Replace only managed paths/tokens; custom domains and unrelated paths stay byte-for-byte.
  for a,b in sorted(mapping,key=lambda v:-len(v[0])):text=text.replace(a,b)
  text=text.replace('/bin/yjunit ','/bin/astriva ').replace('/yjunit-agent --','/astriva-agent --').replace('/yjunit serve','/astriva serve').replace('/yjunit.env','/astriva.env')
  for key in ['User=','Group=','RuntimeDirectory=']:
   text=re.sub(r'(?m)^'+key+r'yjunit(?=-|\s|$)',key+'astriva',text)
  return text.replace('YJUNIT_','ASTRIVA_').replace('Description=YJunit','Description=Astriva')
 # Read and persist originals before stopping any service.
 managed=[P(config),P(cfg['env'] if cfg['role']=='controller' else cfg['agent_config'])]
 if cfg['role']=='controller' and P('/etc/yjunit/directory.json').exists():managed.append(P('/etc/yjunit/directory.json'))
 unit_files=[]
 for name in units:
  p=P('/etc/systemd/system')/name;unit_files.append(p)
  drop=p.with_name(p.name+'.d')
  if drop.exists():
   require(not drop.is_symlink(),'服务覆盖目录不能为软链接')
   unit_files.extend(drop.glob('*.conf'))
 network_files=[]
 if cfg['role']=='agent':
  for name in ['/etc/sysctl.d/90-yjunit-network.conf','/etc/modules-load.d/yjunit-network.conf']:
   p=P(name)
   if p.exists():
    require(not p.is_symlink() and p.stat().st_uid==0 and p.stat().st_mode&0o022==0 and p.read_text().startswith('# Managed by YJunit network tuning\n'),'网络配置不是本安装管理，未修改')
    require(not P(name.replace('yjunit','astriva')).exists(),'目标网络配置已存在，未覆盖');network_files.append(p);mapping.append((name,name.replace('yjunit','astriva')))
 for p in managed+unit_files+network_files:remember(p)
 for i,(name,v) in enumerate(originals.items()):
  if v is not None:(backup/(str(i)+'.original')).write_bytes(v[0]);(backup/(str(i)+'.original')).chmod(0o600)
 save(backup/'inventory.json',{'paths':list(originals),'moves':[(str(a),str(b)) for a,b in moves],'role':cfg['role']})
 try:
  run(['systemctl','stop',units[1],units[0]],timeout=90)
  state_lock=open(data/'service.lock','a');os.chmod(data/'service.lock',0o600);fcntl.flock(state_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
  # Refuse late jobs too, before moving state.
  for f in data.glob('jobs/*.json'):require(json.loads(f.read_text()).get('state') not in ['pending','running'],'维护任务刚刚启动，迁移已取消')
  for a,b in moves:os.rename(a,b);completed.append((a,b))
  run(['groupmod','-n',new,old]);group_changed=True
  run(['usermod','-l',new,old]);user_changed=True
  if path(account.pw_dir)!=account.pw_dir:run(['usermod','-d',path(account.pw_dir),new])
  # Directory moves preserve ownership, usage journals and keys; rename only known executable/env basenames.
  for key in ['binary','env']:
   if key not in cfg:continue
   old_path=P(cfg[key]);parent=P(path(str(old_path.parent)));before=parent/old_path.name;after=P(wanted[key])
   if before!=after and before.exists():
    require(not after.exists(),'目标文件已存在');os.rename(before,after);completed.append((before,after))
  if cfg['role']=='agent':
   marker=P('/etc/astriva-agent/managed-by-yjunit')
   if marker.exists():marker.rename(marker.with_name('managed-by-astriva'));completed.append((marker,marker.with_name('managed-by-astriva')))
   content=json.loads(P(wanted['agent_config']).read_text())
   for k in ['core_path','xray_path','data_dir']:
    if k in content:content[k]=path(content[k])
   # Keep the existing agent group-readable configuration mode and ownership.
   p=P(wanted['agent_config']);st=p.stat();write(p,json.dumps(content,indent=2).encode(),st.st_mode&0o777);os.chown(p,st.st_uid,st.st_gid)
  else:
   p=P(wanted['env']);lines=[]
   for line in p.read_text().splitlines():
    if '=' in line and not line.lstrip().startswith('#'):
     key,value=line.split('=',1);key='ASTRIVA_'+key[7:] if key.startswith('YJUNIT_') else key
     if key in ['ASTRIVA_RELEASE_DIR','ASTRIVA_MAINTENANCE_SOCKET']:value=path(value)
     line=key+'='+value
    lines.append(line)
   write(p,('\n'.join(lines)+'\n').encode())
  for p in network_files:
   dest=P(str(p).replace('yjunit','astriva'));os.rename(p,dest);completed.append((p,dest));write(dest,originals[str(p)][0].replace(b'# Managed by YJunit network tuning',b'# Managed by Astriva network tuning'),0o644)
  newconfig=P(path(str(config)));write(newconfig,json.dumps(wanted,indent=2).encode())
  if cfg['role']=='controller':
   for folder in {P(wanted['env']).parent,P('/var/lib/astriva')}:
    for filename in ['安装信息.txt','管理员登录信息.txt']:
     info=folder/filename
     if not info.is_file():continue
     require(not info.is_symlink() and info.stat().st_uid==0,'安装信息文件来源不安全')
     lines=info.read_text().splitlines()
     if lines:lines[0]=lines[0].replace('YJunit','Astriva')
     for i,line in enumerate(lines[1:],1):
      if line.startswith(('环境文件：','程序目录：','管理命令：','维护：','日志：')):
       lines[i]=unit_text(line).replace('status yjunit','status astriva').replace(' yjunit-maintenance',' astriva-maintenance')
     write(info,('\n'.join(lines)+'\n').encode())

  # Maintenance workers may be shared with another role. Copy only this role's files.
  worker='controller.py' if cfg['role']=='controller' else 'agent.py'
  for name in [worker]+(['uninstall-agent.py'] if cfg['role']=='agent' else []):
   src=P('/usr/local/lib/yjunit-maintenance')/name;dst=P('/usr/local/lib/astriva-maintenance')/name
   if src.exists():write(dst,src.read_bytes(),0o755)
  for p in unit_files:
   dest=P(str(p).replace('/'+old+'.service','/'+new+'.service').replace('/'+units[1],'/'+units[1].replace('yjunit','astriva')))
   write(dest,unit_text(originals[str(p)][0].decode()).encode(),0o644);created.append(dest)
  run(['systemctl','daemon-reload']);newunits=[v.replace('yjunit','astriva') for v in units]
  run(['systemctl','start',newunits[0]],timeout=90)
  if cfg['role']=='controller':
   last=None
   for _ in range(60):
    try:
     with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(wanted['health'],timeout=2) as r:require(r.status==200,'健康检查失败')
     last=None;break
    except Exception as e:last=e;time.sleep(.5)
   require(last is None,'迁移后主控健康检查失败')
  else:
   time.sleep(5);run(['systemctl','is-active','--quiet',newunits[0]])
  state_lock.close()
  run(['systemctl','start',newunits[1]],timeout=60);run(['systemctl','is-active','--quiet',*newunits])
  run(['systemctl','enable',*newunits]);run(['systemctl','disable',*units])
  for p in unit_files:p.unlink(missing_ok=True)
  for name in units:
   drop=P('/etc/systemd/system')/(name+'.d')
   if drop.exists() and not any(drop.iterdir()):drop.rmdir()
  for name in [worker]+(['uninstall-agent.py'] if cfg['role']=='agent' else []):(P('/usr/local/lib/yjunit-maintenance')/name).unlink(missing_ok=True)
  (P(wanted['data'])/'brand-migration-failed.json').unlink(missing_ok=True)
  run(['systemctl','daemon-reload']);save(backup/'result.json',{'success':True,'role':cfg['role'],'service':newunits[0],'config':str(newconfig),'database_renamed':False})
  print('Astriva 目录与服务迁移完成；原凭据、数据库、计量队列已保留。回退记录：'+str(backup),flush=True)
 except BaseException:
  if 'state_lock' in locals():state_lock.close()
  for name in units:subprocess.run(['systemctl','stop',name.replace('yjunit','astriva')],capture_output=True)
  # Restore edited content at its current location before reversing directory moves.
  for name,v in originals.items():
   p=P(name)
   if v is not None:
    target=P(path(name)) if P(path(name)).exists() else p
    target.parent.mkdir(parents=True,exist_ok=True);atomic(target,v[0],v[1]);os.chown(target,v[2],v[3])
  for a,b in reversed(completed):
   if b.exists() and not a.exists():os.rename(b,a)
  for p in created:p.unlink(missing_ok=True)
  if user_changed:subprocess.run(['usermod','-l',old,new],capture_output=True);subprocess.run(['usermod','-d',account.pw_dir,old],capture_output=True)
  if group_changed:subprocess.run(['groupmod','-n',old,new],capture_output=True)
  if data.is_dir():save(data/'brand-migration-failed.json',{'failed_at':now(),'manual_retry':True})
  subprocess.run(['systemctl','daemon-reload']);restored=subprocess.run(['systemctl','start',*units]);save(backup/'result.json',{'success':False,'rolled_back':restored.returncode==0});raise

def brand_schedule(config):
 # Run outside the old service cgroup; migration must be able to stop that service.
 folder=P(CFG['data'])/'brand-runner';folder.mkdir(parents=True,exist_ok=True,mode=0o700);folder.chmod(0o700)
 script=folder/'maintenance.py';atomic(script,P(__file__).read_bytes(),0o700)
 name='astriva-brand-'+CFG['role']
 run(['systemd-run','--unit='+name,'--collect','--property=Type=exec','--property=UMask=0077',sys.executable,str(script),'--config',str(config),'--migrate-brand'],timeout=30)
 # The migration will stop this worker; do not accept another update meanwhile.
 time.sleep(60)

NODE_PROGRAM = P('/usr/local/lib/astriva-agent/astriva-agent')
NODE_COMMAND = P('/usr/local/bin/astriva')

def install_node_command(in_updater=False):
 # The shortcut is optional. A local administrator may already own this name.
 if not NODE_PROGRAM.is_file() or not P('/etc/astriva-agent/managed-by-astriva').is_file():
  return
 if NODE_COMMAND.is_symlink() and NODE_COMMAND.readlink() == NODE_PROGRAM:
  return
 existing = str(NODE_COMMAND) if os.path.lexists(NODE_COMMAND) else shutil.which('astriva')
 if existing:
  print(f'{existing} 已被占用，保留原命令。节点管理可使用 {NODE_PROGRAM}',file=sys.stderr,flush=True)
  return
 try:
  NODE_COMMAND.symlink_to(NODE_PROGRAM)
 except OSError as exc:
  if exc.errno == errno.EEXIST:
   return
  if exc.errno != errno.EROFS or not in_updater:
   raise
  # Older release units mount /usr read-only. Grant only this one-shot ln
  # process access to the command directory. ln without -f cannot overwrite.
  run(['systemd-run','--quiet','--wait','--collect','-p','ProtectSystem=strict',
       '-p','ReadWritePaths=/usr/local/bin','-p','ProtectHome=yes','-p','NoNewPrivileges=yes',
       '-p','CapabilityBoundingSet=','/usr/bin/ln','-sT','--',str(NODE_PROGRAM),str(NODE_COMMAND)],timeout=20)

def main():
 global CFG,ROOT
 os.umask(0o077)
 parser=argparse.ArgumentParser();parser.add_argument('--config',default='/etc/astriva/maintenance.json');parser.add_argument('--migrate-brand',action='store_true');parser.add_argument('--install-node-command',action='store_true');a=parser.parse_args();require(os.geteuid()==0,'维护服务必须由 root 启动')
 if a.install_node_command:return install_node_command()
 config=P(a.config);require(config.stat().st_uid==0 and config.stat().st_mode&0o022==0,'维护配置必须由 root 拥有且不可被其他用户写入');CFG=json.loads(config.read_text())
 if a.migrate_brand:
  try:return brand_migrate(config)
  except Exception:
   failure=P(CFG['data'])/'brand-migration-failed.json'
   if failure.parent.is_dir():save(failure,{'failed_at':now(),'manual_retry':True})
   raise
 if brand_legacy(CFG) and not (P(CFG['data'])/'brand-migration-failed.json').exists():
  try:brand_schedule(config)
  except Exception:save(P(CFG['data'])/'brand-migration-failed.json',{'failed_at':now(),'manual_retry':True})
 ROOT=P(CFG['data']);ROOT.mkdir(parents=True,exist_ok=True,mode=0o700);os.chmod(ROOT,0o700)
 for name in ['jobs','exports','uploads','rollback','work']:(ROOT/name).mkdir(exist_ok=True,mode=0o700)
 # Exactly one maintenance service may manage this installation.
 lock=open(ROOT/'service.lock','w');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
 if CFG.get('role')=='agent':
  if CFG.get('binary')==str(NODE_PROGRAM) and CFG.get('agent_config')=='/etc/astriva-agent/config.json':
   try:install_node_command(in_updater=True)
   except (OSError,Failure) as error:print(f'安装 {NODE_COMMAND} 失败：{error}',file=sys.stderr,flush=True)
  return agent_main()
 recover();cleanup();sock=P(CFG['socket']);sock.parent.mkdir(parents=True,exist_ok=True,mode=0o750);sock.unlink(missing_ok=True)
 server=Server(str(sock),Handler);os.chmod(sock,0o660);server.serve_forever()
def agent_request(path,body=None):
 c=json.loads(P(CFG['agent_config']).read_text());u=urllib.parse.urlsplit(c['controller']);require(u.scheme=='https' and u.path in ['','/'] and not u.username and not u.password and not u.query,'被控主控地址无效')
 req=urllib.request.Request(c['controller'].rstrip('/')+'/api/agent/'+path,data=None if body is None else json.dumps(body).encode(),headers={'Authorization':'Bearer '+c['token'],'User-Agent':'Astriva-Updater/'+VERSION,'Content-Type':'application/json','X-Astriva-Updater-Version':VERSION,'X-Astriva-Arch':arch(),'X-Astriva-Features':('retirement-v1,' if CFG.get('binary')=='/usr/local/lib/astriva-agent/astriva-agent' and CFG.get('service')=='astriva-agent.service' and CFG.get('data')=='/var/lib/astriva-agent-maintenance' and CFG.get('agent_config')=='/etc/astriva-agent/config.json' else '')+'node-repository-v1'})
 class NoRedirect(urllib.request.HTTPRedirectHandler):
  def redirect_request(self,*args):return None
 with urllib.request.build_opener(NoRedirect()).open(req,timeout=180 if path=='release' else 12) as r:return json.load(r)
def agent_report(j):agent_request('update/'+j['id'],{'state':j['state'],'message':j['message']})
def agent_health(expected,timeout=90):
 end=time.monotonic()+timeout
 while time.monotonic()<end:
  try:
   h=agent_request('update')['health']
   if h['healthy'] and h['agent_version']==expected['agent'] and expected['core'] in h['core_version'] and (not expected.get('xray') or expected['xray'] in h.get('xray_version','')):return
  except Exception:pass
  time.sleep(3)
 raise Failure('被控更新后没有通过心跳、内核和配置同步检查')
def agent_rollback(j):
 backup=ROOT/'rollback'/j['id'];service('stop')
 for name in ['astriva-agent','sing-box']:replace(backup/name,P(CFG['binary']).parent/name)
 if j.get('xray_changed'):
  target=P(CFG['binary']).parent/'xray'
  if (backup/'xray').is_file():replace(backup/'xray',target)
  else:target.unlink(missing_ok=True)
 service('start');agent_health(j['previous']);j['rolled_back']=True

def core_lock():
 # The Rust operations CLI takes the same flock on the root-owned config directory.
 fd=os.open(P(CFG['agent_config']).parent,os.O_RDONLY|os.O_DIRECTORY)
 try:fcntl.flock(fd,fcntl.LOCK_EX)
 except BaseException:
  os.close(fd);raise
 return fd

def agent_recover(state, paused):
 if state.exists():
  old=json.loads(state.read_text());installed=P(CFG['binary']).parent/'xray'
  if not paused and old.get('state')=='succeeded' and not installed.is_file():
   try:
    with tempfile.TemporaryDirectory(dir=ROOT/'work',prefix='xray-migrate-') as tmp:
     root,r=bundle(old['version'],P(tmp),node=True);expected=r['components']
     if expected.get('xray'):
      candidate=root/'releases'/('xray-linux-'+arch())
      require(command_version(candidate,True)==expected['xray'] and command_version(CFG['binary'])==expected['agent'],'Xray 迁移组件版本不匹配')
      service('stop');replace(candidate,installed);service('start');agent_health(expected)
   except Exception:
    with contextlib.suppress(Exception):service('start')
    old.update(state='failed',message='配套 Xray 安装未完成，请重新执行服务器更新');save(state,old);log_exception()
 if state.exists():
  j=json.loads(state.read_text())
  if j['state']=='running':
   try:
    if j.get('mutating'):agent_rollback(j)
    elif j.get('stopped'):service('start')
    j.update(state='failed',message='维护进程中断，已回退')
   except Exception:j.update(state='failed',message='维护进程中断，回退未完成，请检查节点维护日志')
   save(state,j)

def agent_main():
 state=ROOT/'agent-job.json'
 paused=P(CFG['agent_config']).with_name('proxy-cores.disabled')
 gate=core_lock()
 try:agent_recover(state,paused.exists())
 finally:os.close(gate)
 while True:
  try:
   retirement=agent_request('retirement').get('task')
   if retirement:
    rid=retirement['id'];require(str(uuid.UUID(rid))==rid and retirement.get('action')=='uninstall','无效卸载任务')
    uninstaller=P('/usr/local/lib/astriva-maintenance/uninstall-agent.py');require(uninstaller.is_file() and not uninstaller.is_symlink() and uninstaller.stat().st_uid==0 and uninstaller.stat().st_mode&0o022==0,'缺少受信任卸载程序')
    run(['systemd-run','--unit=astriva-retire-'+rid,'--collect','--property=Type=exec','--property=UMask=0077',sys.executable,str(uninstaller),rid]);time.sleep(30);continue
   if state.exists():
    j=json.loads(state.read_text())
    if j['state'] in ['succeeded','failed']:
     try:agent_report(j)
     except urllib.error.HTTPError as e:
      if e.code!=404:raise
   response=agent_request('update');task=response.get('job')
   if task and (not state.exists() or json.loads(state.read_text())['id']!=task['id']):
    require(str(uuid.UUID(task['id']))==task['id'],'更新任务编号无效')
    j={'id':task['id'],'version':task['version'],'state':'running','message':'下载并校验更新包'};save(state,j);agent_report(j)
    restart=False;gate=None
    try:
     gate=core_lock();require(not paused.exists(),"本机已停用代理内核，请先恢复内核再更新")
     with tempfile.TemporaryDirectory(dir=ROOT/'work',prefix='agent-') as tmp:
      require(not brand_legacy(CFG),'Astriva 目录迁移尚未完成，请先修复迁移记录')
      root,r=bundle(j['version'],P(tmp),node=True);components=r['components'];require(components.get('maintenance_api')==1,'该发布版本没有兼容的更新协议')
      current=command_version(CFG['binary']);require(version(components['agent'])>=version(current) and version(components['maintenance'])>=version(VERSION),'不允许降级被控或更新服务')
      current_core=command_version(P(CFG['binary']).parent/'sing-box',True)
      core_numbers=lambda v:tuple(map(int,re.findall(r'\d+',v)))
      require(core_numbers(components['core'])>=core_numbers(current_core),'不允许降级内核')
      agent=root/'releases'/('astriva-agent-linux-'+arch());core=root/'releases'/('sing-box-linux-'+arch())
      require(command_version(agent)==components['agent'] and command_version(core,True)==components['core'],'发布组件版本不匹配')
      xray=root/'releases'/('xray-linux-'+arch());installed_xray=P(CFG['binary']).parent/'xray'
      require(components.get('xray') and xray.is_file() and command_version(xray,True)==components['xray'],'Xray 组件版本不匹配')
      previous_xray=command_version(installed_xray,True) if installed_xray.is_file() else ''
      require(not previous_xray or core_numbers(components['xray'])>=core_numbers(previous_xray),'不允许降级 Xray 内核')
      require((root/'deploy/maintenance.py').is_file(),'缺少被控更新服务')
      backup=ROOT/'rollback'/j['id'];backup.mkdir(mode=0o700)
      j['previous']={'agent':current,'core':command_version(P(CFG['binary']).parent/'sing-box',True)}
      j['previous']['xray']=previous_xray
      if installed_xray.is_file():shutil.copyfile(installed_xray,backup/'xray');os.chmod(backup/'xray',0o700)
      j['xray_changed']=True
      for name in ['astriva-agent','sing-box']:shutil.copyfile(P(CFG['binary']).parent/name,backup/name);os.chmod(backup/name,0o700)
      j.update(stopped=True,message='停止被控，保留配置和流量上报日志');save(state,j);agent_report(j);service('stop')
      j['mutating']=True;save(state,j);replace(agent,CFG['binary']);replace(core,P(CFG['binary']).parent/'sing-box');replace(xray,installed_xray);service('start');agent_health(components)
      # The agent-owned usage journal is never rewound during update or rollback.
      replace(root/'deploy/uninstall-agent.py',P(__file__).with_name('uninstall-agent.py'),0o755)
      replace(root/'deploy/maintenance.py',P(__file__),0o755)
      j.update(state='succeeded',message='被控与内核更新完成，配置及流量日志已保留');save(state,j)
      with contextlib.suppress(Exception):agent_report(j)
      restart=True
    except Exception as ex:
     log_exception()
     message=str(ex) if isinstance(ex,Failure) else '更新失败，请检查节点维护服务日志'
     if j.get('mutating'):
      try:agent_rollback(j);message+='；已回退到原版本'
      except Exception:message+='；自动回退未完成，请联系服务器管理员'
     elif j.get('stopped'):
      with contextlib.suppress(Exception):service('start')
     j.update(state='failed',message=message);save(state,j)
     with contextlib.suppress(Exception):agent_report(j)
    finally:
     if gate is not None:os.close(gate)
    if restart:os._exit(0)
  except urllib.error.HTTPError as error:
   if error.code in (401,403):
    # Revoked installations still check for an explicit retirement ticket, but
    # must not poll an invalid identity every 15 seconds indefinitely.
    time.sleep(300);continue
  except Exception:pass # Keep the forwarding service running during API/network outages.
  time.sleep(15)

if __name__=='__main__':main()
