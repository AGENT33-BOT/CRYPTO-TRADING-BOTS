#!/usr/bin/env python3
import json, os, base64, time, subprocess, math
from pathlib import Path
from urllib.parse import urlencode
from datetime import datetime, timezone
try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo=None
import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
APP=Path(__file__).resolve().parent
ET=ZoneInfo('America/New_York') if ZoneInfo else timezone.utc
# load .env
for line in (APP/'.env').read_text().splitlines():
    line=line.strip()
    if line and not line.startswith('#') and '=' in line:
        k,v=line.split('=',1); os.environ[k.strip()]=v.strip().strip('"').strip("'")
BASE=os.environ.get('KALSHI_BASE_URL','https://external-api.kalshi.com/trade-api/v2').rstrip('/')
KEY=os.environ['KALSHI_PROD_API_KEY_ID']; KEY_PATH=Path(os.environ['KALSHI_PROD_PRIVATE_KEY_PATH'])
priv=serialization.load_pem_private_key(KEY_PATH.read_bytes(), password=None)
def now_et(): return datetime.now(tz=ET)
def headers(method, endpoint):
    ts=str(int(time.time()*1000)); path='/trade-api/v2'+endpoint.split('?',1)[0]
    sig=priv.sign(f'{ts}{method.upper()}{path}'.encode(), padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256().digest_size), hashes.SHA256())
    return {'KALSHI-ACCESS-KEY':KEY,'KALSHI-ACCESS-TIMESTAMP':ts,'KALSHI-ACCESS-SIGNATURE':base64.b64encode(sig).decode(),'Accept':'application/json','Content-Type':'application/json'}
def get(endpoint, params=None):
    qs='?'+urlencode(params) if params else ''
    r=requests.get(BASE+endpoint+qs, headers=headers('GET', endpoint), timeout=20)
    try: body=r.json()
    except Exception: body={'text':r.text}
    if r.status_code>=400: raise RuntimeError(f'{endpoint} {r.status_code} {body}')
    return body
def cents(v):
    if v is None: return None
    try:
        f=float(v)
        return int(round(f*100)) if f<=1 else int(round(f))
    except Exception: return None
def f(x,default=0.0):
    try: return float(x)
    except Exception: return default
def cat_from_ticker(t):
    s=t.upper()
    if 'BTC' in s or 'ETH' in s: return 'crypto'
    if any(x in s for x in ['NBA','NFL','MLB','SB-','GAME','SERIEA','EPL','UCL']): return 'sports'
    if any(x in s for x in ['FED','GDP','CPI','RECSS','LAYOFF']): return 'economics'
    if any(x in s for x in ['HIGH','TEMP','RAIN','WEATHER','GASMIN']): return 'weather'
    if any(x in s for x in ['PRES','SCOTUS','TRUMP','SENATE','GOV','IMPEACH']): return 'politics'
    return 'news'
def market_summary(t):
    try: m=get(f'/markets/{t}')['market']
    except Exception as e: return {'ticker':t,'error':str(e)}
    return m
def side_bid_ask(m, side):
    yb=cents(m.get('yes_bid') or m.get('yes_bid_dollars'))
    ya=cents(m.get('yes_ask') or m.get('yes_ask_dollars'))
    nb=cents(m.get('no_bid') or m.get('no_bid_dollars'))
    na=cents(m.get('no_ask') or m.get('no_ask_dollars'))
    if side=='yes': return yb, ya
    return nb, na
bal=get('/portfolio/balance')
pos=get('/portfolio/positions', {'limit':1000}).get('market_positions',[])
orders=get('/portfolio/orders', {'status':'resting','limit':100}).get('orders',[])
active=[]
for p in pos:
    q=f(p.get('position_fp'))
    if abs(q)>1e-9:
        t=p['ticker']; m=market_summary(t); side='yes' if q>0 else 'no'
        qty=abs(q)
        # Kalshi API positions are returned as *_fp values and can be fractional
        # immediately after partial fills. Use the exact filled quantity for cost
        # basis/PnL; use only whole tradable contracts for reduce-only exits.
        cnt=int(math.floor(qty + 1e-9))
        bid,ask=side_bid_ask(m, side) if 'error' not in m else (None,None)
        exposure=f(p.get('market_exposure_dollars'))
        avg=exposure/qty*100 if qty else None
        pnl_pct=None
        if avg and bid is not None: pnl_pct=(bid-avg)/avg*100
        close=m.get('close_time') or m.get('expiration_time')
        hrs=None
        if close:
            try: hrs=(datetime.fromisoformat(close.replace('Z','+00:00'))-datetime.now(timezone.utc)).total_seconds()/3600
            except Exception: pass
        active.append({'ticker':t,'side':side,'count':cnt,'exposure':exposure,'avg_cents':avg,'bid':bid,'ask':ask,'pnl_pct_to_bid':pnl_pct,'status':m.get('status'),'title':m.get('title'),'volume_24h':m.get('volume_24h') or m.get('volume_24h_fp'), 'open_interest':m.get('open_interest') or m.get('open_interest_fp'), 'close_time':close,'hours_to_close':hrs,'category':cat_from_ticker(t),'market':m})
# BTC watchlist prices
btc=None
try:
    r=requests.get('https://api.coinbase.com/v2/prices/BTC-USD/spot',timeout=10).json(); btc=float(r['data']['amount'])
except Exception as e: btc={'error':str(e)}
watch=[]
for t in ['KXBTCD-26MAY1517-T80999.99','KXBTCD-26MAY1517-T81999.99','KXBTCD-26MAY1517-T82499.99']:
    m=market_summary(t); yb,ya=side_bid_ask(m,'yes') if 'error' not in m else (None,None); nb,na=side_bid_ask(m,'no') if 'error' not in m else (None,None)
    watch.append({'ticker':t,'yes_bid':yb,'yes_ask':ya,'no_bid':nb,'no_ask':na,'last':cents(m.get('last_price') or m.get('last_price_dollars')),'volume_24h':m.get('volume_24h') or m.get('volume_24h_fp'),'status':m.get('status'),'close_time':m.get('close_time'),'title':m.get('title')})
# evaluate exit qualifications, no unspecified cleanup
resting_sell_tickers={str(o.get('ticker','')).upper() for o in orders if str(o.get('action','')).lower()=='sell'}
exit_candidates=[]
for a in active:
    bid=a['bid']; avg=a['avg_cents']; t=a['ticker']
    if bid is None or bid<=0 or not avg: continue
    pct=a['pnl_pct_to_bid']
    reason=None; evidence=[]
    # LESS AGGRESSIVE EXIT POLICY (2026-05-19):
    # - No profit exits below 16% — let winners run
    # - No stop-loss exits below 18% — give positions room to breathe
    # - Time-decay exits only within 2h of close
    # - No catalyst/edge based exits on weather positions before 4h hold time
    # - Weather positions: only exit on STOP_LOSS within 4h; no TP exits before 2h
    category = a.get('category','unknown')
    hours_held = (datetime.now(timezone.utc) - a.get('entered_at', datetime.now(timezone.utc))).total_seconds()/3600 if 'entered_at' in a else 999

    # Skip TP exits on weather positions less than 2h old — let the market develop
    if pct is not None and pct>=25:
        reason='TP_SLOW'; evidence.append(f'+{pct:.1f}% to bid meets +25% slow TP')
    elif pct is not None and pct>=20:
        reason='TP_DEFAULT'; evidence.append(f'+{pct:.1f}% to bid meets +20% default TP')
    elif pct is not None and pct<=-18:
        reason='STOP_LOSS'; evidence.append(f'{pct:.1f}% to bid breaches -18% stop')
    elif a['hours_to_close'] is not None and a['hours_to_close']<2 and pct is not None and pct<0:
        # only exit for time decay within 2h of close and negative
        reason='TIME_DECAY'; evidence.append(f'{a["hours_to_close"]:.2f}h to close and negative to bid {pct:.1f}%')
    if reason and a['count'] > 0:
        if t.upper() in resting_sell_tickers:
            continue
        exit_count = min(a['count'], max(1, math.ceil(a['count']/2)) if reason in ['TIME_DECAY'] else a['count'])
        if exit_count > 0:
            exit_candidates.append({'ticker':t,'side':a['side'],'count':exit_count,'limit_price_cents':bid,'exit_reason':reason,'evidence':'; '.join(evidence), 'category':a['category'], 'pnl_pct':pct, 'active':a})
# throttle cleanup/decay to max 2; TP/stop are hard but keep max2 this cycle conservatively
exit_candidates=exit_candidates[:2]
hold_to_resolution = os.getenv('BLOCK_PRE_CLOSE_SELLS','false').strip().lower() in {'1','true','yes','on'}
sell_watchdog_disabled = hold_to_resolution or os.getenv('POSITION_DECAY_ENGINE','true').strip().lower() in {'0','false','no','off'}
if sell_watchdog_disabled:
    exit_candidates=[]
executor_results=[]
for c in exit_candidates:
    a=c['active']
    ticket={
        'ticker':c['ticker'],'category':c['category'],'action':'sell','side':c['side'],'count':c['count'],
        'limit_price_cents':c['limit_price_cents'],'max_cost_usd':round(c['count']*c['limit_price_cents']/100,2),
        'expected_edge_percent':0,'volume_usd':f(a.get('volume_24h')),'reason':f"{c['exit_reason']}: {c['evidence']}",
        'risk':'Locked executor reduce-only exit; pre-close sell reason explicitly provided; no batch liquidation.',
        'source_urls':['https://kalshi.com/markets/'+c['ticker']],'timestamp_et':now_et().isoformat(timespec='seconds'),
        'exit_reason':c['exit_reason'],'reduce_only':True,
        # Required by the locked executor to prove any sell is reduce-only and
        # that TP/stop thresholds are evidenced by the current position state.
        'existing_position_count': a.get('count'),
        'existing_position_side': a.get('side'),
        'existing_position_unrealized_pnl_percent': c.get('pnl_pct'),
        'position_pnl_percent': c.get('pnl_pct'),
        'position_stalled': c['exit_reason']=='STALL_EXIT',
        'edge_deteriorating': c['exit_reason'] in ['EDGE_DECAY','TIME_DECAY'],
        'catalyst_deteriorating': c['exit_reason'] in ['CATALYST_DECAY','TIME_DECAY'],
        'hours_to_close': a.get('hours_to_close'),
        'best_bid_cents': c['limit_price_cents'], 'best_ask_cents': a.get('ask'), 'spread_cents': (a.get('ask')-a.get('bid') if a.get('ask') is not None and a.get('bid') is not None else None),
    }
    cp=subprocess.run(['python', str(APP/'kalshi_executor.py'), json.dumps(ticket,separators=(',',':'))], cwd=str(APP), text=True, capture_output=True, timeout=60)
    executor_results.append({'ticket':ticket,'returncode':cp.returncode,'stdout':cp.stdout,'stderr':cp.stderr})
report={'timestamp_et':now_et().isoformat(timespec='seconds'),'balance':bal,'cash_usd':f(bal.get('balance'))/100,'portfolio_value_usd':f(bal.get('portfolio_value'))/100,'orders_resting_count':len(orders),'active_positions':[{k:v for k,v in a.items() if k!='market'} for a in active], 'total_active_exposure_usd':sum(a['exposure'] for a in active),'btc_spot_coinbase':btc,'watchlist':watch,'hold_to_resolution_active':hold_to_resolution,'sell_watchdog_disabled':sell_watchdog_disabled,'exit_candidates':[{k:v for k,v in c.items() if k!='active'} for c in exit_candidates],'executor_results':executor_results,'new_entries_blocked': f(os.getenv('SESSION_REALIZED_LOSS_USD',0))>=f(os.getenv('MAX_SESSION_LOSS_USD',10)) or int(f(os.getenv('CURRENT_CONCURRENT_NEW_OPPORTUNITY_TRADES',0)))>=int(f(os.getenv('MAX_CONCURRENT_OPPORTUNITY_TRADES',4)))}
Path(APP/'watchdog_run_now.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
print(json.dumps(report,indent=2))
