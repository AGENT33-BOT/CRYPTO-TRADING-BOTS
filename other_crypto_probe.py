
import os,json,time,base64,requests
from pathlib import Path
from urllib.parse import urlencode
from datetime import datetime, timezone, timedelta
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
APP=Path('C:/Users/digim/kalshi-autopilot')
for raw in (APP/'.env').read_text().splitlines():
 s=raw.strip()
 if s and not s.startswith('#') and '=' in s:
  k,v=s.split('=',1); os.environ[k.strip()]=v.strip().strip('"').strip("'")
BASE=os.environ.get('KALSHI_BASE_URL','https://external-api.kalshi.com/trade-api/v2').rstrip('/')
KEY=os.environ['KALSHI_PROD_API_KEY_ID']; priv=serialization.load_pem_private_key(Path(os.environ['KALSHI_PROD_PRIVATE_KEY_PATH']).read_bytes(), password=None)
def hdr(method, endpoint):
 ts=str(int(time.time()*1000)); path='/trade-api/v2'+endpoint.split('?',1)[0]
 sig=priv.sign(f'{ts}{method.upper()}{path}'.encode(), padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256().digest_size), hashes.SHA256())
 return {'KALSHI-ACCESS-KEY':KEY,'KALSHI-ACCESS-TIMESTAMP':ts,'KALSHI-ACCESS-SIGNATURE':base64.b64encode(sig).decode(),'Accept':'application/json'}
def get(endpoint, params=None):
 r=requests.get(BASE+endpoint+('?' + urlencode(params) if params else ''),headers=hdr('GET',endpoint),timeout=20)
 try: j=r.json()
 except Exception: j={'text':r.text}
 return r.status_code,j
for ev in ['KXETHD-26MAY1817','KXETHD-26MAY1917','KXSOLD-26MAY1817','KXSOLD-26MAY1917','KXDOGED-26MAY1817','KXDOGED-26MAY1917']:
 code,j=get('/events/'+ev, {'with_nested_markets':'true'})
 print('\n###',ev,'HTTP',code)
 if code>=400:
  print(str(j)[:300]); continue
 e=j.get('event',{}); ms=e.get('markets',[]) or j.get('markets',[])
 print(e.get('title'), 'markets', len(ms))
 for m in ms[:8]:
  print(m.get('ticker'), '|', m.get('subtitle') or m.get('title'), '| yes', m.get('yes_bid'), m.get('yes_ask'), 'no', m.get('no_bid'), m.get('no_ask'), 'vol24', m.get('volume_24h') or m.get('volume_24h_fp'), 'close', m.get('close_time') or m.get('expiration_time'))
