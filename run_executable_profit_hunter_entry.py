#!/usr/bin/env python3
import json, math, os, subprocess
from pathlib import Path
from datetime import datetime
try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo=None
APP=Path(__file__).resolve().parent
ET=ZoneInfo('America/New_York') if ZoneInfo else None
for raw in (APP/'.env').read_text(encoding='utf-8').splitlines():
    line=raw.strip()
    if line and not line.startswith('#') and '=' in line:
        k,v=line.split('=',1); os.environ[k.strip()]=v.strip().strip('"').strip("'")
ph=json.loads((APP/'profit_hunter.json').read_text(encoding='utf-8'))
def env_float(name, default):
    try: return float(os.environ.get(name, default))
    except Exception: return default
max_executor_cost=env_float('MAX_ORDER_COST_USD', 20.0)
max_duration_hours=env_float('MAX_CONTRACT_DURATION_HOURS', -1)
# Select best executable profit_hunter candidate after hard executor constraints observed: price 15-80c, volume >=2000,
# edge>=1.5, spread<=5, no existing same-event exposure, and within configured max contract duration.
selected=[]; used=set(); skipped=[]
for c in ph.get('top_candidates',[]):
    skip=None
    if c.get('category') not in {'crypto','weather','economics','sports'}: skip='category not auto-allowed'
    elif c.get('has_existing_same_event_exposure'): skip='same-event exposure already open'
    elif not c.get('external_signal_favors_outcome'): skip='external signal not favorable'
    elif c.get('expected_edge_percent',0)<1.5 or c.get('spread',99)>5: skip='edge/spread below threshold'
    elif not (15 <= int(c.get('ask',-1)) <= 80): skip='price outside executor band'
    elif float(c.get('volume_24h') or 0) < 2000: skip='volume below threshold'
    elif max_duration_hours > 0 and float(c.get('hours_to_close') or 9999) > max_duration_hours: skip=f"duration {float(c.get('hours_to_close') or 9999):.2f}h > {max_duration_hours:.2f}h"
    if skip:
        skipped.append({'ticker':c.get('ticker'), 'side':c.get('side'), 'reason':skip})
        continue
    ev=c.get('event_ticker') or c['ticker']
    if ev in used:
        skipped.append({'ticker':c.get('ticker'), 'side':c.get('side'), 'reason':'same event already selected'})
        continue
    selected.append(c); used.add(ev)
    if len(selected)>=1: break
results=[]
for c in selected:
    price=int(c['ask']); tier_cost=12.00 if c.get('profit_score',0)<80 else 25.00
    max_cost=min(tier_cost, max_executor_cost)
    count=max(1,int(math.floor(max_cost*100/price))); cost=round(count*price/100,2)
    ticket={
        'ticker':c['ticker'],'event_ticker':c.get('event_ticker'),'category':c['category'],'action':'buy','side':c['side'],
        'count':count,'limit_price_cents':price,'max_cost_usd':cost,'expected_edge_percent':c['expected_edge_percent'],
        'volume_usd':float(c.get('volume_24h') or 0),'reason':f"profit_hunter executable: {c.get('model_note','')} edge {c['expected_edge_percent']}pp, spread {c.get('spread')}c, score {c.get('profit_score')}",
        'risk':'Guarded autopilot quality opportunity; no same-event exposure; passes executor price/volume constraints; limit order only.',
        'source_urls':c.get('source_urls') or [],'timestamp_et':datetime.now(tz=ET).isoformat(timespec='seconds') if ET else datetime.now().isoformat(timespec='seconds'),
        'hours_to_close':c.get('hours_to_close'),'close_time':c.get('close_time'),'best_bid_cents':c.get('bid'),'best_ask_cents':c.get('ask'),'spread_cents':c.get('spread'),
        'external_signal_favors_outcome':True,'volatility_clarity':'clear' if c['category']=='weather' else 'moderate','data_quality':'fresh','market_title':c.get('title'),'subtitle':c.get('subtitle'),
        'model_prob_pct':c.get('model_prob_pct'),'profit_hunter_score':c.get('profit_score')
    }
    p=APP/f"ticket_executable_{c['ticker']}_{c['side']}.json"; p.write_text(json.dumps(ticket,indent=2),encoding='utf-8')
    cp=subprocess.run(['python',str(APP/'kalshi_executor.py'),'--ticket',str(p)],cwd=str(APP),text=True,capture_output=True,timeout=90)
    results.append({'ticket_file':str(p),'ticket':ticket,'returncode':cp.returncode,'stdout':cp.stdout,'stderr':cp.stderr})
print(json.dumps({'selected_count':len(selected),'skipped':skipped[:20],'results':results},indent=2))
