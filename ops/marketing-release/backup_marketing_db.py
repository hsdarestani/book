import os, subprocess, sys, shutil
from django.db import connection
assert connection.vendor == 'postgresql'
cfg=connection.settings_dict
env=os.environ.copy()
for key,name in [('NAME','PGDATABASE'),('USER','PGUSER'),('PASSWORD','PGPASSWORD'),('HOST','PGHOST'),('PORT','PGPORT')]:
    if cfg.get(key):
        env[name]=str(cfg[key])
    else:
        env.pop(name,None)
with connection.cursor() as cur:
    cur.execute("SHOW server_version_num")
    major=int(cur.fetchone()[0])//10000
candidate=f'/usr/lib/postgresql/{major}/bin/pg_dump'
binary=candidate if os.path.isfile(candidate) else shutil.which('pg_dump')
assert binary
# Django shell may print an import banner; use a child process with a clean output file
# descriptor redirected by the outer shell and suppress banner via --no-imports.
result=subprocess.run([binary,'--format=custom','--no-owner','--no-acl'],env=env,stdout=sys.stdout.buffer,stderr=subprocess.PIPE)
if result.returncode:
    msg=result.stderr.decode(errors='replace').lower()
    categories={'authentication':'auth','permission denied':'permission','version mismatch':'version','connection':'connection','role':'role'}
    print('BACKUP_ERROR_CATEGORY='+next((v for k,v in categories.items() if k in msg),'other'),file=sys.stderr)
    raise SystemExit(1)
