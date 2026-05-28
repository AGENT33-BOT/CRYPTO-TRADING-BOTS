#!/usr/bin/env python3
import csv, re

with open('trades.csv') as f:
    lines = f.readlines()

buy_total = 0.0
sell_total = 0.0
fees = 0.0
buy_count = 0
sell_count = 0

for line in lines[1:]:
    parts = line.strip().split(',')
    if len(parts) < 14: continue
    status = parts[2].strip('" ')
    action = parts[8].strip('" ')
    result = parts[3]
    
    if action == 'buy':
        try:
            cost = float(parts[12].strip('" '))
            buy_total += cost
            buy_count += 1
        except: pass
    elif action == 'sell':
        try:
            rev = float(parts[12].strip('" '))
            sell_total += rev
            sell_count += 1
        except: pass
    
    # Extract fees - the result blob has escaped JSON
    for m in re.finditer(r'taker_fees_dollars["\':\s]+([0-9.]+)', result):
        fees += float(m.group(1))

print(f'=== TOTALS (all time) ===')
print(f'Buys:           {buy_count} trades totaling ${buy_total:.2f}')
print(f'Sells:          {sell_count} trades totaling ${sell_total:.2f}')
print(f'Fees detected:  ${fees:.2f}')
net = sell_total - buy_total - fees
print(f'NET P&L:        ${net:.2f}')
print()
print(f'Current cash:   check account balance above')
