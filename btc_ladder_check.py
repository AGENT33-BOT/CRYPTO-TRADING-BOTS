#!/usr/bin/env python3
import os,json,time,base64,math
from pathlib import Path
from urllib.parse import urlencode
from datetime import datetime, timezone
import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
APP=Path(__file__).resolve().parent
for raw in (APP/'.env').read_text().splitlines():
    s=raw.strip()
    if s and not s.startswith('#') and '=' in s:
        k,v=s.split('=',1); os.environ[k.strip()]=v.strip().strip('"').strip("'")
BASE=os.environ.get('KALSHI_BASE_URL','https://external-api.kalshi.com/trade-api/v2').rstrip('/')
KEY=os.environ['KALSHI_PROD_API_KEY_ID']
priv=serialization.load_pem_private_key(Path(os.environ['KALSHI_PROD_PRIVATE_KEY_PATH']).read_bytes(), password=None)
def hdr(method, endpoint):
    ts=str(int(time.time()*1000)); path='/trade-api/v2'+endpoint.split('?',1)[0]
    sig=priv.sign(f'{ts}{method.upper()}{path}'.encode(), padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256().digest_size), hashes.SHA256())
    return {'KALSHI-ACCESS-KEY':KEY,'KALSHI-ACCESS-TIMESTAMP':ts,'KALSHI-ACCESS-SIGNATURE':base64.b64encode(sig).decode(),'Accept':'application/json'}
def get(endpoint, params=None):
    r=requests.get(BASE+endpoint+('?' + urlencode(params) if params else ''), headers=hdr('GET',endpoint), timeout=20)
    try: j=r.json()
    except Exception: j={'text':r.text}
    if r.status_code>=400: return {'error':r.status_code,'body':j}
    return j
def cents(v):
    if v is None: return None
    f=float(v); return int(round(f*100)) if f<=1 else int(round(f))
def fl(v,d=0):
    try: return float(v)
    except Exception: return d
btc=float(requests.get('https://api.coinbase.com/v2/prices/BTC-USD/spot',timeout=10).json()['data']['amount'])
strikes=[76999.99,77249.99,77499.99,77749.99,77999.99,78249.99,78499.99,78749.99,78999.99,79249.99,79499.99,79749.99,79999.99]
event=os.environ.get('BTC_DAILY_EVENT','KXBTCD-26MAY1717')
out={'timestamp_utc':datetime.now(timezone.utc).isoformat(timespec='seconds'),'btc_coinbase':btc,'event':event,'markets':[]}
for st in strikes:
    t=f'{event}-T{st:.2f}'
    data=get('/markets/'+t)
    if 'market' not in data:
        out['markets'].append({'ticker':t, **data}); continue
    m=data['market']; close=m.get('close_time') or m.get('expiration_time')
    hrs=(datetime.fromisoformat(close.replace('Z','+00:00'))-datetime.now(timezone.utc)).total_seconds()/3600 if close else None
    rec={k:m.get(k) for k in ['ticker','title','status','yes_bid','yes_ask','no_bid','no_ask','last_price','volume_24h','volume','open_interest','close_time','rules_primary']}
    rec.update({'hours_to_close':hrs,'yes_bid_c':cents(m.get('yes_bid') or m.get('yes_bid_dollars')),'yes_ask_c':cents(m.get('yes_ask') or m.get('yes_ask_dollars')),'no_bid_c':cents(m.get('no_bid') or m.get('no_bid_dollars')),'no_ask_c':cents(m.get('no_ask') or m.get('no_ask_dollars'))})
    # score both sides conservatively same as current policy
    sides=[]
    for side,ask,bid in [('yes',rec['yes_ask_c'],rec['yes_bid_c']),('no',rec['no_ask_c'],rec['no_bid_c'])]:
        if ask is None or bid is None: continue
        spread=ask-bid
        if ask<15 or ask>80 or spread>4: continue
        daily_sigma=0.018; sig=daily_sigma*math.sqrt(max(0.1,hrs or 1)/24)*btc
        z=(btc-st)/sig
        p_yes=0.5*(1+math.erf(z/math.sqrt(2)))
        p=(p_yes if side=='yes' else 1-p_yes)*100
        edge=p-ask
        score=min(25,10+15*min(1,fl(m.get('volume_24h') or m.get('volume'))/10000))+(20 if (hrs or 99)<=12 else 15)+(10 if spread<=2 else 6)+10+max(0,min(30,edge*4))+(5 if ((side=='yes' and btc>st) or (side=='no' and btc<st)) else -5)
        sides.append({'side':side,'ask':ask,'bid':bid,'spread':spread,'model_prob_pct':round(p,1),'edge_pct':round(edge,1),'score':round(score,1)})
    rec['side_scores']=sides
    out['markets'].append(rec)
print(json.dumps(out,indent=2))
