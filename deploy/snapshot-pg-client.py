#!/usr/bin/env python3
"""Copy trusted, already installed PostgreSQL clients into a root-owned snapshot.
The maintenance worker must never execute database-user-writable tools/libraries.
Run again after a PostgreSQL major upgrade, then restart astriva-maintenance.
"""
import argparse,os,pathlib,re,shutil,subprocess,tempfile
P=pathlib.Path

def snapshot(source,target):
 assert os.geteuid()==0,'Run as root'
 source=P(source).resolve();target=P(target).absolute()
 assert source.is_dir() and target!=source and not target.is_relative_to(source),'Invalid snapshot path'
 target.parent.mkdir(parents=True,exist_ok=True)
 for parent in [target.parent,*target.parent.parents]:
  assert parent.stat().st_uid==0 and not parent.stat().st_mode&0o022,'Snapshot parents must be root-owned and not writable by other users'
 if target.exists():
  assert not target.is_symlink() and target.stat().st_uid==0 and not target.stat().st_mode&0o022,'Unsafe existing snapshot'
 with tempfile.TemporaryDirectory(prefix='.pgclient-',dir=target.parent) as tmp:
  stage=P(tmp);(stage/'bin').mkdir(mode=0o755);(stage/'lib').mkdir(mode=0o755)
  todo=[source/'bin'/t for t in ['psql','pg_dump','pg_restore']];copied=set()
  env={**os.environ,'LC_ALL':'C'};env.pop('LD_LIBRARY_PATH',None);env.pop('LD_PRELOAD',None)
  for f in todo:
   assert f.is_file(),'Missing PostgreSQL tool: '+str(f)
   out=subprocess.check_output(['ldd',str(f)],env=env,text=True)
   assert 'not found' not in out,'Missing PostgreSQL library'
   for path in re.findall(r'=> (/\S+)',out):
    lib=P(path)
    if lib.is_relative_to(source):
     if str(lib) not in copied:
      shutil.copyfile(lib,stage/'lib'/lib.name);os.chmod(stage/'lib'/lib.name,0o644);copied.add(str(lib));todo.append(lib)
    else:
     for p in [lib.resolve(),*lib.resolve().parents]:
      assert p.stat().st_uid==0 and not p.stat().st_mode&0o022,'Unsafe external library: '+str(p)
   if f.parent==source/'bin':shutil.copyfile(f,stage/'bin'/f.name);os.chmod(stage/'bin'/f.name,0o755)
  env['LD_LIBRARY_PATH']=str(stage/'lib')
  for f in (stage/'bin').iterdir():
   linked=subprocess.check_output(['ldd',str(f)],env=env,text=True)
   assert str(source) not in linked and 'not found' not in linked,'Client still depends on database-user-writable files'
   subprocess.run([str(f),'--version'],env=env,check=True,stdout=subprocess.DEVNULL)
  # Install files atomically; do not remove previous snapshot before replacement.
  target.mkdir(exist_ok=True,mode=0o755);target.chmod(0o755)
  for sub in ['bin','lib']:
   (target/sub).mkdir(exist_ok=True,mode=0o755)
   assert not (target/sub).is_symlink() and (target/sub).stat().st_uid==0 and not (target/sub).stat().st_mode&0o022,'Unsafe snapshot subdirectory'
   (target/sub).chmod(0o755)
   for f in (stage/sub).iterdir():
    dest=target/sub/f.name;tmpdest=dest.with_name(dest.name+'.next')
    if tmpdest.exists():assert not tmpdest.is_symlink() and tmpdest.stat().st_uid==0
    shutil.copyfile(f,tmpdest);os.chmod(tmpdest,f.stat().st_mode&0o777);os.replace(tmpdest,dest)
 print('Root-owned PostgreSQL client snapshot:',target)

if __name__=='__main__':
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('--source',default='/www/server/pgsql');p.add_argument('--target',default='/usr/local/lib/astriva-pgclient');a=p.parse_args();snapshot(a.source,a.target)
