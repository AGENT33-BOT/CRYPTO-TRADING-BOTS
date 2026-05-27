#!/usr/bin/env python3
import json, math, subprocess
from pathlib import Path
from datetime import datetime
try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None
APP=Path(__file__).resolve().parent
ET=ZoneInfo('America/New_York') if ZoneInfo else None
ph=json.loads((APP/'profit_hunter.json').read_text(encoding='utf-8'))
selected=[]
used_events=set()
for c in ph.get('top_candidates',[]):
    if c.get('category') not in {'crypto','weather','economics','sports'}: continue
    if c.get('expected_edge_percent',0) < 1.5: continue
    if c.get('spread',99) > 5: continue
    if not c.get('external_signal_favors_outcome', False): continue
    if c.get('has_existing_same_event_exposure'): continue
    ev=c.get('event_ticker') or c.get('ticker')
    if ev in used_events: continue
    # Quality pass: choose only first two distinct high-scoring profit_hunter opportunities.
    selected.append(c); used_events.add(ev)
    if len(selected) >= 2: break
results=[]
for c in selected:
    price=int(c['ask'])
    max_cost=12.00 if c.get('profit_score',0) < 80 else 25.00
    count=max(1, int(math.floor(max_cost*100/price)))
    cost=round(count*price/100,2)
    ticket={
        'ticker': c['ticker'],
        'event_ticker': c.get('event_ticker'),
        'category': c['category'],
        'action':'buy',
        'side': c['side'],
        'count': count,
        'limit_price_cents': price,
        'max_cost_usd': cost,
        'expected_edge_percent': c['expected_edge_percent'],
        'volume_usd': float(c.get('volume_24h') or 0),
        'reason': f"profit_hunter: {c.get('model_note','')} edge {c['expected_edge_percent']}pp, spread {c.get('spread')}c, score {c.get('profit_score')}",
        'risk':'Guarded autopilot quality opportunity; no same-event exposure; limit order only.',
        'source_urls': c.get('source_urls') or [],
        'timestamp_et': datetime.now(tz=ET).isoformat(timespec='seconds') if ET else datetime.now().isoformat(timespec='seconds'),
        'hours_to_close': c.get('hours_to_close'),
        'close_time': c.get('close_time'),
        'best_bid_cents': c.get('bid'),
        'best_ask_cents': c.get('ask'),
        'spread_cents': c.get('spread'),
        'external_signal_favors_outcome': True,
        'volatility_clarity': 'clear' if c['category']=='weather' else 'moderate',
        'data_quality':'fresh',
        'market_title': c.get('title'),
        'subtitle': c.get('subtitle'),
        'model_prob_pct': c.get('model_prob_pct'),
        'profit_hunter_score': c.get('profit_score')
    }
    p=APP/f"ticket_{c['ticker']}_{c['side']}.json"
    p.write_text(json.dumps(ticket, indent=2), encoding='utf-8')
    cp=subprocess.run(['python', str(APP/'kalshi_executor.py'), '--ticket', str(p)], cwd=str(APP), text=True, capture_output=True, timeout=90)
    results.append({'ticket_file':str(p),'ticket':ticket,'returncode':cp.returncode,'stdout':cp.stdout,'stderr':cp.stderr})
print(json.dumps({'selected_count':len(selected),'results':results}, indent=2))
