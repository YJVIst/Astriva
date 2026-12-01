#!/usr/bin/env python3
"""Install a release bundle using an existing Baota PostgreSQL and website.
Does not install/replace PostgreSQL or Nginx. Configure HTTPS/proxy in Baota.
"""
import shutil,argparse,fcntl,hashlib,importlib.util,ipaddress,json,os,pathlib,re,secrets,socket,subprocess,sys,urllib.parse
P=pathlib.Path
ROOT=P(__file__).resolve().parent
spec=importlib.util.spec_from_file_location('installer',ROOT/'install.py');installer=importlib.util.module_from_spec(spec);spec.loader.exec_module(installer)
BASE=P('/var/lib/astriva/baota-installer');STATE=BASE/'state.json'

def require(ok,msg):
 if not ok:raise RuntimeError(msg)

def main():
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('--bundle',type=P,default=ROOT.parent);p.add_argument('--answers-file',type=P,help='Root-only JSON for unattended setup; prefer interactive setup');p.add_argument('--pg-root',type=P,default=P('/www/server/pgsql'));p.add_argument('--harden-fresh-pg',action='store_true',help='Only for a fresh, dedicated PostgreSQL: set admin password and require local password authentication');p.add_argument('--show',action='store_true');a=p.parse_args()
 require(os.geteuid()==0,'请使用宝塔 root 终端');os.umask(0o077)
 if not a.show:installer.check_community_installation()
 require(P('/run/systemd/system').exists() and P('/www/server/panel').is_dir(),'需要运行 systemd 的宝塔 Linux 服务器')
 BASE.mkdir(parents=True,exist_ok=True,mode=0o700)
 with open(BASE/'install.lock','w') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
  if a.show:
   print(installer.read_utf8(BASE/'安装信息.txt'));return
  release=json.loads(installer.read_utf8(a.bundle/'release.json'));arch={'x86_64':'amd64','aarch64':'arm64'}.get(os.uname().machine)
  require(release['arch']==arch,'发布包架构与服务器不一致')
  for name,digest in release['files'].items():
   f=(a.bundle/name).resolve();require(f.is_relative_to(a.bundle.resolve()) and hashlib.sha256(f.read_bytes()).hexdigest()==digest,'发布包校验失败：'+name)
  if STATE.exists():
   s=json.loads(installer.read_utf8(STATE))
   if installer.BIN.exists():
    current=installer.run([str(installer.BIN),'--version']).stdout.strip().split()[-1]
    require(tuple(map(int,current.split('.')))<=tuple(map(int,release['version'].lstrip('v').split('.'))),'已安装版本更新；请勿用旧安装包覆盖，请使用后台更新')
  else:
   require(not installer.ENV.exists() and not installer.BIN.exists(),'已有 Astriva 部署；请使用后台更新，不要重复初始化')
   if a.answers_file:
    require(a.answers_file.stat().st_uid==0 and not a.answers_file.stat().st_mode&0o077,'应答文件必须 root 所有、权限 600')
    s=json.loads(installer.read_utf8(a.answers_file))
   else:
    s={k:installer.prompt(label,default,secret) for k,label,default,secret in [('domain','面板域名（不含 https://）','',False),('site','站点名称','Astriva',False),('email','管理员邮箱','',False),('password','管理员密码（至少 12 字节）','',True),('db_name','宝塔已创建的 PgSQL 数据库名称','astriva',False),('db_user','对应数据库用户名','astriva',False),('db_password','对应数据库密码','',True)]}
    require(s['password']==installer.prompt('再次输入管理员密码',secret=True),'两次密码不一致')
   s['domain']=s['domain'].lower().strip();s['email']=s['email'].lower().strip();s.setdefault('port',18220);s.setdefault('db_port',5432)
   require(len(s['domain'])<=253 and '.' in s['domain'] and all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',x) for x in s['domain'].split('.')),'域名格式错误')
   try:ipaddress.ip_address(s['domain']);raise RuntimeError('请填写域名，不能使用 IP')
   except ValueError:pass
   require(re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',s['email']) and len(s['email'])<=254,'管理员账户请填写邮箱')
   require(2<=len(s['site'])<=32 and 12<=len(s['password'].encode())<=128,'站点名称需 2–32 字，管理员密码需 12–128 字节')
   require(all(isinstance(v,str) and not any(ord(c)<32 or ord(c)==127 for c in v) for v in [s['site'],s['email'],s['password'],s['db_password']]),'输入不能包含控制字符')
   require(all(re.fullmatch('[a-z][a-z0-9_]{0,30}',s[k]) and s[k] not in ['postgres','template0','template1'] for k in ['db_name','db_user']),'请使用独立的数据库与用户名，只含小写字母、数字、下划线')
   require(1024<=int(s['port'])<=65535 and 1<=int(s['db_port'])<=65535,'端口无效')
   with socket.socket() as sock:sock.bind(('127.0.0.1',s['port']))
   s.update(mode='https',origin='https://'+s['domain'],data_key=secrets.token_hex(32),phase='prepared')
   installer.atomic(STATE,json.dumps(s,ensure_ascii=False,indent=2))
  # Snapshot matching clients; the web and postgres users cannot replace updater executables.
  client=P('/usr/local/lib/astriva-pgclient')
  installer.run([sys.executable,str(ROOT/'snapshot-pg-client.py'),'--source',str(a.pg_root),'--target',str(client)])
  pg_env={**os.environ,'LD_LIBRARY_PATH':str(client/'lib'),'PGCONNECT_TIMEOUT':'10','PGPORT':str(s['db_port'])}
  adminfile=P('/www/server/panel/data/postgresAS.json')
  admin=json.loads(installer.read_utf8(adminfile)) if adminfile.exists() else {}
  def pg(query,db='postgres'):
   # Password is never placed in command arguments or installation logs.
   if admin.get('password'):
    cmd=[str(client/'bin/psql'),'-h','127.0.0.1','-U','postgres'];env={**pg_env,'PGPASSWORD':admin['password']}
   else:
    cmd=['runuser','-u','postgres','--',str(client/'bin/psql')];env=pg_env
   r=installer.run_process(cmd+['-X','-At','-v','ON_ERROR_STOP=1','-d',db],input=query,capture_output=True,env=env)
   require(r.returncode==0,'PostgreSQL 管理连接或配置失败；请先在宝塔 PgSQL 设置管理员密码，并确认本机连接正常')
   return r.stdout.strip()
  db,user=s['db_name'],s['db_user']
  require(pg(f"SELECT count(*) FROM pg_database WHERE datname='{db}'")=='1','请先在宝塔数据库 → PgSQL 创建指定数据库')
  app_env={**pg_env,'PGHOST':'127.0.0.1','PGUSER':user,'PGPASSWORD':s['db_password'],'PGDATABASE':db}
  r=installer.run_process([str(client/'bin/psql'),'-X','-At','-c','SELECT current_user'],env=app_env,capture_output=True)
  require(r.returncode==0 and r.stdout.strip()==user,'数据库用户或密码不正确')
  if s['phase']=='prepared':
   require(pg("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%' AND c.relkind IN ('r','p')",db)=='0','首次安装仅接管空数据库，不会覆盖已有数据')
   pg(f'ALTER DATABASE "{db}" OWNER TO "{user}"; ALTER ROLE "{user}" NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS; ALTER ROLE "{user}" IN DATABASE "{db}" SET search_path=public;')
   pg(f'ALTER SCHEMA public OWNER TO "{user}";',db)
  if a.harden_fresh_pg:
   require(pg(f"SELECT count(*) FROM pg_database WHERE datname NOT IN ('postgres','template0','template1','{db}')")=='0' and pg(f"SELECT count(*) FROM pg_roles WHERE rolcanlogin AND rolname NOT IN ('postgres','{user}')")=='0','有其他 PostgreSQL 数据库或用户，不自动修改认证；按教程由数据库管理员检查 pg_hba.conf')
   hba=P(pg('SHOW hba_file'));backup=BASE/'pg_hba.conf.before'
   if not backup.exists():installer.atomic(backup,installer.read_utf8(hba))
   if not admin.get('password'):
    admin={'username':'postgres','password':secrets.token_hex(24)}
    # Before switching to TCP password auth, use the current local postgres session.
    password=admin['password'];admin={}
    pg("SET password_encryption='scram-sha-256'; ALTER ROLE postgres PASSWORD '"+password+"';")
    admin={'username':'postgres','password':password};installer.atomic(adminfile,json.dumps(admin))
   # Re-encode the dedicated role password as SCRAM, escaping it as a SQL literal.
   escaped=s['db_password'].replace("'","''")
   pg(f"SET password_encryption='scram-sha-256'; ALTER ROLE \"{user}\" PASSWORD '{escaped}';")
   # Keep PostgreSQL ownership/mode: never replace its configuration with a root-only file.
   hba.write_text('local all postgres peer\nlocal all all scram-sha-256\nhost all all 127.0.0.1/32 scram-sha-256\nhost all all ::1/128 scram-sha-256\n')
   pg('SELECT pg_reload_conf();')
  wrong={**app_env,'PGPASSWORD':secrets.token_hex(32)}
  r=subprocess.run([str(client/'bin/psql'),'-X','-At','-c','SELECT 1'],env=wrong,capture_output=True)
  require(r.returncode!=0,'数据库错误密码仍可登录（trust 认证）；新建专用 PgSQL 请加 --harden-fresh-pg 重试，已有其他应用请按教程配置认证')
  require(pg(f"SELECT NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls) FROM pg_roles WHERE rolname='{user}'")=='t','应用数据库用户权限过高')
  s['phase']='database';installer.atomic(STATE,json.dumps(s,ensure_ascii=False,indent=2))
  old_environment=installer.environment
  def environment(state):
   e=old_environment(state);e['DATABASE_URL']=f"postgres://{urllib.parse.quote(user,safe='')}:{urllib.parse.quote(s['db_password'],safe='')}@127.0.0.1:{s['db_port']}/{db}";return e
  installer.environment=environment
  with open(BASE/'install.log','a',encoding='utf-8') as log:
   installer.LOG=log;installer.install_files(s,a.bundle,['--pg-client-dir',str(client)],ROOT/'configure-maintenance.py')
  s['phase']='ready';s['version']=release['version'];installer.atomic(STATE,json.dumps(s,ensure_ascii=False,indent=2))
  info=f"Astriva 宝塔部署信息（仅 root 可读；初始密码，改密后不会自动同步）\n访问地址：{s['origin']}/login\n站点名称：{s['site']}\n管理员账户：{s['email']}\n管理员密码：{s['password']}\n数据库：{db}\n数据库用户：{user}\n数据库密码：{s['db_password']}\n数据库地址：127.0.0.1:{s['db_port']}\nRust 监听：127.0.0.1:{s['port']}\n环境文件：/etc/astriva/astriva.env\n请在宝塔为域名配置 HTTPS，并反向代理到上述 Rust 监听地址。\n"
  installer.atomic(BASE/'安装信息.txt',info)
  print('Rust 面板与维护服务已安装。信息保存在 '+str(BASE/'安装信息.txt')+'；下一步按教程配置宝塔 SSL 和反向代理。')

if __name__=='__main__':
 try:main()
 except (Exception,KeyboardInterrupt) as e:
  print('安装未完成：'+str(e)+'\n可重新运行同一命令；状态与日志：'+str(BASE),file=sys.stderr);sys.exit(1)
