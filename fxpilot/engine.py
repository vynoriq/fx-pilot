"""Core maths: indicators, position size, P&L, the classic strategy, its backtest and the paper ledger.

Prices are bars: dicts {t (unix seconds), o, h, l, c}. A "spec" describes the instrument at the broker:
{tick_value, tick_size, contract_size, volume_min, volume_max, volume_step, digits, spread_price}.
Nothing in this file can send an order to a broker.
"""
from __future__ import annotations

import math
import time

TIMEFRAMES = ('M1', 'M5', 'M15', 'M30', 'H1', 'H4', 'D1')
TF_MINUTES = {'M1': 1, 'M5': 5, 'M15': 15, 'M30': 30, 'H1': 60, 'H4': 240, 'D1': 1440}
DEFAULTS = {
    'symbols': ['EURUSD', 'GBPUSD', 'XAUUSD'], 'timeframe': 'M15',
    'ema_fast': 20, 'ema_slow': 50, 'rsi_period': 14, 'rsi_buy': 52, 'rsi_sell': 48,
    'atr_period': 14, 'sl_atr': 1.5, 'tp_atr': 3.0,
    'risk_pct': 1.0, 'start_balance': 10000.0, 'max_open': 3, 'daily_loss_pct': 3.0,
    'interval_sec': 60, 'session_filter': False, 'session_start': 7, 'session_end': 20,
}


class FxError(ValueError):
    pass


# ---------------------------------------------------------------- indicators
def ema(values, period):
    out, k, prev = [], 2 / (period + 1), None
    for v in values:
        prev = v if prev is None else v * k + prev * (1 - k)
        out.append(prev)
    return out


def rsi(closes, period=14):
    out = [50.0] * len(closes)
    if len(closes) <= period:
        return out
    gains = losses = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    ag, al = gains / period, losses / period
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        ag = (ag * (period - 1) + max(d, 0)) / period
        al = (al * (period - 1) + max(-d, 0)) / period
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def atr(highs, lows, closes, period=14):
    trs = [highs[0] - lows[0]] if highs else []
    for i in range(1, len(closes)):
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    out, prev = [], None
    for t in trs:
        prev = t if prev is None else (prev * (period - 1) + t) / period
        out.append(prev)
    return out


def indicators(bars, s):
    closes = [b['c'] for b in bars]
    return {'ef': ema(closes, s['ema_fast']), 'es': ema(closes, s['ema_slow']), 'rsi': rsi(closes, s['rsi_period']),
            'atr': atr([b['h'] for b in bars], [b['l'] for b in bars], closes, s['atr_period'])}


def signal_from(ind, bars, i, s):
    """Classic strategy on CLOSED bar i: EMA cross confirmed by RSI. Returns ('buy'|'sell'|None, atr)."""
    if i < max(s['ema_slow'], s['atr_period'], s['rsi_period']) + 2:
        return None, 0
    a = ind['atr'][i]
    if s.get('session_filter'):
        hour = time.gmtime(bars[i]['t']).tm_hour
        if not (s['session_start'] <= hour < s['session_end']):
            return None, a
    ef, es, r = ind['ef'], ind['es'], ind['rsi'][i]
    if ef[i - 1] <= es[i - 1] and ef[i] > es[i] and r >= s['rsi_buy']:
        return 'buy', a
    if ef[i - 1] >= es[i - 1] and ef[i] < es[i] and r <= s['rsi_sell']:
        return 'sell', a
    return None, a


def signal_at(bars, i, s):
    return signal_from(indicators(bars[:i + 1], s), bars, i, s)


# ---------------------------------------------------------------- size and P&L
def value_per_price(spec):
    """Account-currency value of a 1.0 price move for 1 lot."""
    tv, ts = spec.get('tick_value') or 0, spec.get('tick_size') or 0
    if tv > 0 and ts > 0:
        return tv / ts
    return spec.get('contract_size') or 100000.0


def lots_for(risk_money, sl_dist, spec):
    vpp = value_per_price(spec)
    if sl_dist <= 0 or vpp <= 0:
        return 0.0
    raw = risk_money / (sl_dist * vpp)
    step = spec.get('volume_step') or 0.01
    lots = math.floor(raw / step + 1e-9) * step
    lots = max(spec.get('volume_min') or 0.01, min(spec.get('volume_max') or 100.0, lots))
    return round(lots, 2)


def pnl(side, entry, exit_, lots, spec):
    d = (exit_ - entry) if side == 'buy' else (entry - exit_)
    return round(d * lots * value_per_price(spec), 2)


# ---------------------------------------------------------------- classic backtest
def backtest(bars, s, spec=None, symbol=''):
    spec = spec or {}
    bal = float(s['start_balance'])
    eq = [{'t': bars[0]['t'], 'equity': bal}] if bars else []
    pos, trades = None, []
    peak, max_dd = bal, 0.0
    spread = spec.get('spread_price', 0.0)
    ind = indicators(bars, s)
    for i in range(1, len(bars) - 1):
        b = bars[i]
        if pos:
            hit = None
            if pos['side'] == 'buy':
                if b['l'] <= pos['sl']:
                    hit = pos['sl']
                elif b['h'] >= pos['tp']:
                    hit = pos['tp']
            else:
                if b['h'] >= pos['sl']:
                    hit = pos['sl']
                elif b['l'] <= pos['tp']:
                    hit = pos['tp']
            if hit is not None:
                p = pnl(pos['side'], pos['entry'], hit, pos['lots'], spec)
                bal += p
                trades.append({**pos, 'exit': hit, 'exit_t': b['t'], 'pnl': p})
                pos = None
                eq.append({'t': b['t'], 'equity': round(bal, 2)})
                peak = max(peak, bal)
                max_dd = max(max_dd, (peak - bal) / peak * 100 if peak else 0)
        if pos is None:
            sig, a = signal_from(ind, bars, i, s)
            if sig and a > 0:
                nxt = bars[i + 1]
                entry = nxt['o'] + (spread if sig == 'buy' else 0)
                sl_d, tp_d = a * s['sl_atr'], a * s['tp_atr']
                lots = lots_for(bal * s['risk_pct'] / 100, sl_d, spec)
                if lots > 0:
                    pos = {'symbol': symbol, 'side': sig, 'entry': entry, 'lots': lots, 't': nxt['t'],
                           'sl': entry - sl_d if sig == 'buy' else entry + sl_d, 'tp': entry + tp_d if sig == 'buy' else entry - tp_d}
    wins = [t for t in trades if t['pnl'] > 0]
    gp, gl = sum(t['pnl'] for t in wins), -sum(t['pnl'] for t in trades if t['pnl'] <= 0)
    return {'symbol': symbol, 'bars': len(bars), 'trades': len(trades), 'wins': len(wins), 'losses': len(trades) - len(wins),
            'win_rate': round(len(wins) * 100 / len(trades), 1) if trades else 0,
            'profit_factor': round(gp / gl, 2) if gl > 0 else (99 if gp > 0 else 0),
            'net': round(bal - s['start_balance'], 2), 'return_pct': round((bal - s['start_balance']) * 100 / s['start_balance'], 2),
            'max_drawdown_pct': round(max_dd, 2), 'final_balance': round(bal, 2), 'equity': eq[-400:], 'last_trades': trades[-30:],
            'from': bars[0]['t'] if bars else None, 'to': bars[-1]['t'] if bars else None}


# ---------------------------------------------------------------- classic paper step
def paper_step(ledger, s, symbol, bars, tick, spec, now=None, log=None):
    """One loop step for one symbol with the classic strategy. Mutates the ledger. bars include the forming bar."""
    now = now or time.time()
    say = log or (lambda m: None)
    day = time.strftime('%Y-%m-%d', time.gmtime(now))
    if ledger.get('day') != day:
        ledger['day'] = day
        ledger['day_start_balance'] = ledger['balance']
    for p in [x for x in ledger['positions'] if x['symbol'] == symbol]:
        price = tick['bid'] if p['side'] == 'buy' else tick['ask']
        p['price'] = price
        p['floating'] = pnl(p['side'], p['entry'], price, p['lots'], spec)
        hit = None
        if p['side'] == 'buy':
            hit = 'SL' if price <= p['sl'] else 'TP' if price >= p['tp'] else None
        else:
            hit = 'SL' if price >= p['sl'] else 'TP' if price <= p['tp'] else None
        if hit:
            exit_price = p['sl'] if hit == 'SL' else p['tp']
            profit = pnl(p['side'], p['entry'], exit_price, p['lots'], spec)
            ledger['balance'] = round(ledger['balance'] + profit, 2)
            ledger['positions'].remove(p)
            ledger['closed'].append({**{k: v for k, v in p.items() if k not in ('price', 'floating')},
                                     'exit': exit_price, 'exit_time': now, 'pnl': profit, 'reason': hit})
            ledger['closed'] = ledger['closed'][-1000:]
            say(f'{symbol} {p["side"].upper()} closed ({hit}) {profit:+.2f}')
    if ledger['day_start_balance'] - ledger['balance'] >= ledger['day_start_balance'] * s['daily_loss_pct'] / 100:
        if ledger.get('halted_day') != day:
            ledger['halted_day'] = day
            say(f'Daily loss limit ({s["daily_loss_pct"]}%) reached: no new trades today.')
        return
    if len(bars) < 3 or any(x['symbol'] == symbol for x in ledger['positions']) or len(ledger['positions']) >= s['max_open']:
        return
    closed_t = bars[-2]['t']
    if ledger.setdefault('last_bar', {}).get(symbol) == closed_t:
        return
    ledger['last_bar'][symbol] = closed_t
    sig, a = signal_at(bars, len(bars) - 2, s)
    if not sig or a <= 0:
        return
    entry = tick['ask'] if sig == 'buy' else tick['bid']
    sl_d, tp_d = a * s['sl_atr'], a * s['tp_atr']
    lots = lots_for(ledger['balance'] * s['risk_pct'] / 100, sl_d, spec)
    if lots <= 0:
        return
    d = spec.get('digits', 5)
    pos = {'id': f'{symbol}-{int(now)}', 'symbol': symbol, 'side': sig, 'entry': entry, 'lots': lots, 'time': now,
           'sl': round(entry - sl_d if sig == 'buy' else entry + sl_d, d), 'tp': round(entry + tp_d if sig == 'buy' else entry - tp_d, d)}
    ledger['positions'].append(pos)
    say(f'{symbol} PAPER {sig.upper()} {lots} lot @ {entry} (SL {pos["sl"]}, TP {pos["tp"]})')


def new_ledger(balance):
    return {'balance': float(balance), 'start_balance': float(balance), 'positions': [], 'closed': [], 'equity': [],
            'day': '', 'day_start_balance': float(balance), 'last_bar': {}, 'created': time.time()}


def ledger_summary(ledger, now=None):
    floating = sum(p.get('floating', 0) for p in ledger['positions'])
    closed = ledger['closed']
    today = time.strftime('%Y-%m-%d', time.gmtime(now or time.time()))
    today_pnl = sum(c['pnl'] for c in closed if time.strftime('%Y-%m-%d', time.gmtime(c.get('exit_time') or 0)) == today)
    wins = sum(1 for c in closed if c['pnl'] > 0)
    return {'balance': round(ledger['balance'], 2), 'equity': round(ledger['balance'] + floating, 2), 'floating': round(floating, 2),
            'today_pnl': round(today_pnl, 2), 'open': len(ledger['positions']), 'closed': len(closed),
            'win_rate': round(wins * 100 / len(closed), 1) if closed else 0,
            'net': round(ledger['balance'] - ledger['start_balance'], 2), 'start_balance': ledger['start_balance']}
