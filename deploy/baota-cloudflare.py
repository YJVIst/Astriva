#!/usr/bin/env python3
"""Optional Cloudflare real-client-IP configuration for one existing Baota site."""
import argparse,ipaddress,os,pathlib,re,subprocess
p=argparse.ArgumentParser(description=__doc__);p.add_argument('--domain',required=True);a=p.parse_args();P=pathlib.Path
assert os.geteuid()==0,'Run as root'
assert len(a.domain)<=253 and '.' in a.domain and all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',s) for s in a.domain.split('.')),'Invalid domain'
base=P('/www/server/panel/vhost/nginx');assert (base/(a.domain+'.conf')).is_file(),'Baota site does not exist'
nets=[]
for family in ['v4','v6']:
 data=subprocess.check_output(['curl','--proto','=https','--tlsv1.2','-fsSL','--retry','3','--max-time','30','https://www.cloudflare.com/ips-'+family],text=True)
 values=[ipaddress.ip_network(v) for v in data.splitlines() if v];assert values and all(n.version==int(family[1:]) and n.prefixlen>0 for n in values),'Invalid official IP list'
 nets+=values
path=base/'extension'/a.domain/'astriva-cloudflare.conf';path.parent.mkdir(parents=True,exist_ok=True)
for item in [path.parent,*path.parent.parents]:assert item.stat().st_uid==0 and not item.stat().st_mode&0o022,'Unsafe configuration directory'
assert not path.is_symlink(),'Refuse symlink configuration'
old=path.read_bytes() if path.exists() else None
text='# Astriva: trust CF-Connecting-IP only from official Cloudflare ranges.\n'+''.join('set_real_ip_from '+str(n)+';\n' for n in nets)+'real_ip_header CF-Connecting-IP;\nreal_ip_recursive on;\n'
path.write_text(text);path.chmod(0o644)
try:
 subprocess.run(['/www/server/nginx/sbin/nginx','-t'],check=True)
 subprocess.run(['/www/server/nginx/sbin/nginx','-s','reload'],check=True)
except:
 if old is None:path.unlink()
 else:path.write_bytes(old)
 raise
print('Configured trusted Cloudflare source ranges for '+a.domain+' only. Rerun when Cloudflare updates its ranges.')
