#!/usr/bin/env python3
"""Bind maintenance to a root-owned installation, including custom manual paths."""
import argparse,json,os,pathlib,pwd,re,shlex,shutil,subprocess,sys,urllib.parse
P=pathlib.Path
p=argparse.ArgumentParser(description=__doc__)
p.add_argument('--role',choices=['controller','agent'],default='controller')
p.add_argument('--binary');p.add_argument('--env',default='/etc/astriva/astriva.env');p.add_argument('--releases',default='/usr/local/lib/astriva/releases');p.add_argument('--service');p.add_argument('--data');p.add_argument('--socket',default='/run/astriva-maintenance/control.sock');p.add_argument('--agent-config',default='/etc/astriva-agent/config.json')
p.add_argument('--pg-client-dir',help='Root-owned PostgreSQL client snapshot (bin/ and lib/)')
a=p.parse_args();assert os.geteuid()==0,'Run as root'
controller=a.role=='controller';binary=P(a.binary or ('/usr/local/lib/astriva/astriva' if controller else '/usr/local/lib/astriva-agent/astriva-agent')).resolve();service=a.service or ('astriva.service' if controller else 'astriva-agent.service');assert re.fullmatch(r'[a-zA-Z0-9@_.-]+',service)
for f in [binary,P(a.env if controller else a.agent_config)]:
 assert f.is_absolute() and f.is_file() and f.stat().st_uid==0 and f.stat().st_mode&0o022==0,'Installation binaries/config must be root-owned and not group/world writable'
for f in [binary,P(a.env if controller else a.agent_config).resolve()]:
 for parent in f.parents:
  assert parent.stat().st_uid==0 and parent.stat().st_mode&0o022==0,'Installation parent directories must be root-owned and not writable by unprivileged users'
subprocess.run(['systemctl','cat',service],check=True,stdout=subprocess.DEVNULL)
data=P(a.data or ('/var/lib/astriva-maintenance' if controller else '/var/lib/astriva-agent-maintenance')).resolve();data.mkdir(parents=True,exist_ok=True,mode=0o700);os.chmod(data,0o700)
config=P('/etc/astriva/maintenance.json' if controller else '/etc/astriva-agent/maintenance.json');config.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
cfg={'role':a.role,'binary':str(binary),'service':service,'data':str(data)}
group='root';write=[str(data),str(binary.parent),'/usr/local/lib/astriva-maintenance']
if controller:
 env={}
 for line in P(a.env).read_text().splitlines():
  if line and not line.startswith('#') and '=' in line:
   k,v=line.split('=',1);env[k]=v.strip().strip('"').strip("'")
 listen=env.get('ASTRIVA_LISTEN','127.0.0.1:18220');port=int(listen.rsplit(':',1)[1]);host='[::1]' if listen.startswith('[') else '127.0.0.1';assert 1<=port<=65535
 cfg.update(env=str(P(a.env).resolve()),releases=str(P(a.releases).resolve()),socket=a.socket,health=f'http://{host}:{port}/api/health')
 user=subprocess.check_output(['systemctl','show',service,'-p','User','--value'],text=True).strip() or 'root';group=pwd.getpwnam(user).pw_gid
 socket=P(a.socket);socket.parent.mkdir(parents=True,exist_ok=True,mode=0o750);os.chown(socket.parent,0,group);os.chmod(socket.parent,0o750)
 write += [str(P(a.env).resolve().parent),str(P(a.releases).resolve()),str(socket.parent)]
 # Add only a socket setting; preserve custom environments and existing service hardening.
 drop=P('/etc/systemd/system')/(service+'.d');drop.mkdir(parents=True,exist_ok=True)
 (drop/'maintenance.conf').write_text('[Service]\nEnvironment="ASTRIVA_MAINTENANCE_SOCKET='+a.socket+'"\nEnvironment="TZ=Asia/Hong_Kong"\n')
else:cfg['agent_config']=str(P(a.agent_config).resolve())
for path in write:
 assert '\n' not in path and '\r' not in path
 P(path).mkdir(parents=True,exist_ok=True)
 for parent in [P(path),*P(path).parents]:
  assert parent.stat().st_uid==0 and parent.stat().st_mode&0o022==0,'Maintenance paths must be root-owned and not writable by unprivileged users'
pg_environment=''
if a.pg_client_dir:
 assert controller,'PostgreSQL clients apply only to the controller'
 client=P(a.pg_client_dir).resolve();assert client.is_absolute() and not any(ord(c)<32 or c in '%\"\'\\:' for c in str(client)), 'Unsafe PostgreSQL client path'
 for f in [client/'bin'/name for name in ['psql','pg_dump','pg_restore']]+list((client/'lib').glob('*')):
  assert f.is_file() and not f.is_symlink() and f.stat().st_uid==0 and f.stat().st_mode&0o022==0,'PostgreSQL clients/libraries must be root-owned regular files'
  for parent in f.parents:
   assert parent.stat().st_uid==0 and parent.stat().st_mode&0o022==0,'Unsafe PostgreSQL client parent directory'
 cfg['pg_client_dir']=str(client)
 pg_environment=f'Environment="PATH={client}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"\nEnvironment="LD_LIBRARY_PATH={client}/lib"'
config.write_text(json.dumps(cfg,indent=2));os.chmod(config,0o600)
program=P('/usr/local/lib/astriva-maintenance')/('controller.py' if controller else 'agent.py');program.parent.mkdir(parents=True,exist_ok=True,mode=0o755);os.chmod(program.parent,0o755)
tmp=program.with_suffix('.next');shutil.copyfile(P(__file__).with_name('maintenance.py'),tmp);os.chmod(tmp,0o755);os.replace(tmp,program)
if not controller:
 target=program.with_name('uninstall-agent.py');shutil.copyfile(P(__file__).with_name('uninstall-agent.py'),target);os.chmod(target,0o755)
unit='astriva-maintenance.service' if controller else 'astriva-agent-updater.service'
runtime_line=('RuntimeDirectory='+str(P(a.socket).parent.relative_to('/run'))+'\nRuntimeDirectoryMode=0750') if controller and P(a.socket).parent.is_relative_to('/run') else ''
text=f'''[Unit]
Description=Astriva {a.role} maintenance service
After=network-online.target
Wants=network-online.target
RequiresMountsFor={" ".join(shlex.quote(x) for x in dict.fromkeys(write))}
[Service]
User=root
Group={group}
{runtime_line}
ExecStart={shlex.quote(sys.executable)} {shlex.quote(str(program))} --config {shlex.quote(str(config))}
Restart=always
RestartSec=5
UMask=0077
Environment=TZ=Asia/Hong_Kong
{pg_environment}
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=no
PrivateTmp=yes
ReadWritePaths={' '.join(shlex.quote(x) for x in dict.fromkeys(write))}
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
MemoryMax=768M
TasksMax=64
TimeoutStopSec=30
[Install]
WantedBy=multi-user.target
'''
(P('/etc/systemd/system')/unit).write_text(text)
subprocess.run(['systemctl','daemon-reload'],check=True);subprocess.run(['systemctl','enable',unit],check=True,stdout=subprocess.DEVNULL);subprocess.run(['systemctl','restart',unit],check=True)
print('Maintenance configured:',unit)
