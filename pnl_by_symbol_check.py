#!/usr/bin/env python3
"""Per-symbol realised P&L from the raw FILL-activity ledger.

Independent of broker_view / learning.load_trades(): paginates
/v2/account/activities directly and signs the cash flows by hand.

Read-only. Run: python3 pnl_by_symbol_check.py
"""
import os
import time
import json
from collections import defaultdict
import requests
from dotenv import load_dotenv

TB = '/Users/amandaai/.openclaw/workspace/trading_bot'
load_dotenv(f'{TB}/.env', override=True)
H = {'APCA-API-KEY-ID': os.environ.get('ALPACA_API_KEY', ''),
     'APCA-API-SECRET-KEY': os.environ.get('ALPACA_API_SECRET', '')}
B = 'https://paper-api.alpaca.markets/v2'


def get(path, **params):
    last = None
    for attempt in range(5):
        try:
            r = requests.get(f'{B}{path}', headers=H, timeout=30, params=params)
            if r.status_code == 200:
                return r.json()
            last = f'HTTP {r.status_code} {r.text[:160]}'
            if r.status_code == 422:
                break
        except Exception as e:
            last = repr(e)
        time.sleep(1.5 * (attempt + 1))
    raise SystemExit(f'{path} failed: {last}')


def all_activities(atypes=('FILL',)):
    """Paginate /account/activities exactly the way pnl_reconciled.py does:
    direction=asc, page_size=100, page_token cursor, dedupe by activity id."""
    out = {}
    for a in atypes:
        cursor = None
        for _ in range(80):
            params = {'direction': 'asc', 'page_size': 100}
            if a:
                params['activity_types'] = a
            if cursor:
                params['page_token'] = cursor
            rows = get('/account/activities', **params)
            if not rows:
                break
            new = 0
            for row in rows:
                k = row.get('id')
                if k and k not in out:
                    out[k] = row
                    new += 1
            if new == 0:
                break
            cursor = rows[-1].get('id')
    return list(out.values())


def to_f(v, d=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def main():
    fills = all_activities(('FILL',))
    fees = all_activities(('FEE',))
    per = defaultdict(lambda: {'buy': 0.0, 'sell': 0.0, 'fees': 0.0, 'n': 0})
    total = 0.0
    for f in fills:
        sym = f.get('symbol')
        if not sym:
            continue
        qty = to_f(f.get('qty'))
        px = to_f(f.get('price'))
        side = (f.get('side') or '').lower()
        amt = qty * px
        if side == 'buy':
            per[sym]['buy'] += amt
            total -= amt
        else:  # sell / sell_short
            per[sym]['sell'] += amt
            total += amt
        per[sym]['n'] += 1
    for f in fees:
        sym = f.get('symbol')
        if sym:
            per[sym]['fees'] += to_f(f.get('net_amount'))
        total += to_f(f.get('net_amount'))

    rows = []
    for sym, d in per.items():
        pnl = d['sell'] - d['buy'] + d['fees']
        rows.append((pnl, sym, d))
    rows.sort(reverse=True)

    print('=' * 78)
    print(f'PER-SYMBOL REALISED P&L  ({len(fills)} FILL rows, {len(fees)} FEE rows)')
    print('=' * 78)
    print(f"{'symbol':8s}{'gross P&L':>14s}{'fees':>10s}{'net P&L':>13s}{'fills':>9s}")
    gross_total = 0.0
    for pnl, sym, d in rows:
        g = d['sell'] - d['buy']
        gross_total += g
        print(f"{sym:8s}{g:>14,.2f}{d['fees']:>10,.2f}{pnl:>13,.2f}{d['n']:>9d}")
    print('-' * 78)
    print(f"{'TOTAL':8s}{gross_total:>14,.2f}"
          f"{sum(d['fees'] for _, _, d in rows):>10,.2f}{total:>13,.2f}")
    print()
    print('CROSS-CHECK vs pnl_reconciled.py: gross +39,175.53 | net +39,165.74')
    print(f'  computed gross = {gross_total:,.2f}   computed net = {total:,.2f}')

    top = rows[0]
    rest = sum(p for p, _, _ in rows[1:])
    print()
    print(f"TOP SYMBOL : {top[1]}  net {top[0]:,.2f}")
    print(f"ALL OTHERS : {rest:,.2f}  ({len(rows)-1} symbols)")
    if total:
        print(f"CONCENTRATION: {top[0]/total*100:.1f}% of lifetime net profit is {top[1]}")
    pos = sum(p for p, _, _ in rows if p > 0)
    neg = sum(p for p, _, _ in rows if p < 0)
    print(f"WINNERS: {sum(1 for p,_,_ in rows if p>0)} symbols (+{pos:,.2f}) | "
          f"LOSERS: {sum(1 for p,_,_ in rows if p<0)} symbols ({neg:,.2f})")


if __name__ == '__main__':
    main()
