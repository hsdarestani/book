"""Encrypt aggregate input JSON from stdin with the server public key."""
import sys,json,zlib,base64,datetime
from pathlib import Path
from cryptography.hazmat.primitives import serialization,hashes
from cryptography.hazmat.primitives.asymmetric import padding
data=json.load(sys.stdin)
assert set(data)=={'meta','ga4','jetpack'}
key=serialization.load_pem_public_key(Path(__file__).with_name('public.pem').read_bytes())
payload=zlib.compress(json.dumps({'generated_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'snapshot':data},separators=(',',':')).encode(),9)
blocks=[base64.b64encode(key.encrypt(payload[i:i+280],padding.OAEP(mgf=padding.MGF1(hashes.SHA256()),algorithm=hashes.SHA256(),label=None))).decode() for i in range(0,len(payload),280)]
print(json.dumps({'version':1,'blocks':blocks},separators=(',',':')))
