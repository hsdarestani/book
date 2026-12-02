"""Decrypt only bounded aggregate snapshots, never execute payload contents."""
import base64,datetime,json,subprocess,sys,zlib
from pathlib import Path
KEY='/opt/aesthetic-book/marketing-sync/snapshot-key.pem'
try:
    raw=Path(sys.argv[1]).read_bytes()
    if len(raw)>100000: raise ValueError()
    e=json.loads(raw)
    if set(e)!= {'version','blocks'} or e['version']!=1 or not 1<=len(e['blocks'])<=128: raise ValueError()
    chunks=[]
    for b in e['blocks']:
        c=base64.b64decode(b,validate=True)
        if len(c)!=384: raise ValueError()
        p=subprocess.run(['openssl','pkeyutl','-decrypt','-inkey',KEY,'-pkeyopt','rsa_padding_mode:oaep','-pkeyopt','rsa_oaep_md:sha256','-pkeyopt','rsa_mgf1_md:sha256'],input=c,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,check=True,timeout=10)
        chunks.append(p.stdout)
    dec=zlib.decompressobj()
    raw=dec.decompress(b''.join(chunks),100001)
    if len(raw)>100000 or not dec.eof or dec.unused_data or dec.unconsumed_tail: raise ValueError()
    x=json.loads(raw)
    if set(x)!= {'generated_at','snapshot'}: raise ValueError()
    ts=datetime.datetime.fromisoformat(x['generated_at'])
    age=datetime.datetime.now(datetime.timezone.utc)-ts
    if age>datetime.timedelta(hours=2) or age<datetime.timedelta(minutes=-5): raise ValueError()
    sys.stdout.write(json.dumps(x['snapshot'],separators=(',',':')))
except Exception:
    sys.exit('Encrypted aggregate snapshot rejected.')
