"""PRO engine (paper trading only). Standard library only.

On top of the classic EMA-cross strategy in engine.py:
  * 4 strategies, chosen per market regime:  pullback (trend continuation, buy the dip in an up-trend),
    breakout (Donchian channel break with rising volatility), trend (EMA cross + RSI, the old one),
    reversion (Bollinger + RSI extremes, only when the market is ranging).
  * Filters: higher-timeframe trend must agree, ADX regime (trend vs range), spread vs ATR, trading session,
    cool-down after a loss on the same symbol.
  * Trade management: stop to breakeven at +1R, ATR trailing stop after +1.5R, honest fills (a gap through the stop
    fills at the worse price), spread + commission costs.
  * Account guards: risk % per trade, daily loss limit, weekly loss limit, max drawdown from the equity peak (halts
    new trades), max open trades, max exposure per currency (no 3 x "short USD" at once).
  * Auto-tune: each symbol is tested on the first 70% of its history and must ALSO be profitable on the unseen last
    30% (out-of-sample) - otherwise the symbol is not traded. This is the main protection against curve-fitting.
Nothing here can send a real order."""
from __future__ import annotations

import math
import time

from . import engine as fx

STRATEGIES = ('pullback', 'breakout', 'trend', 'reversion')
PRO_DEFAULTS = {
    'engine': 'pro', 'strategies': ['pullback', 'breakout', 'trend'], 'htf_factor': 8, 'htf_ema': 50,
    'adx_period': 14, 'adx_trend': 22, 'adx_range': 18, 'donchian': 20, 'bb_period': 20, 'bb_dev': 2.0,
    'max_spread_atr': 0.25, 'breakeven_r': 1.0, 'trail_start_r': 1.5, 'trail_atr': 1.2, 'cooldown_bars': 4,
    'max_dd_pct': 10.0, 'weekly_loss_pct': 6.0, 'max_currency_exposure': 2, 'commission_per_lot': 0.0,
    'session_filter': True, 'session_start': 7, 'session_end': 20, 'profiles': {},
    # learning and protection layer
    'floor_pct': 8.0, 'lock_pct': 50.0, 'lock_after_pct': 3.0, 'news_filter': True, 'news_before_min': 30, 'news_after_min': 30,
    'auto_retune': True, 'retune_days': 7, 'self_pause': True, 'pause_min_trades': 20,
}
SAFE_PRESET = {'risk_pct': 0.5, 'max_open': 3, 'daily_loss_pct': 2.0, 'max_dd_pct': 8.0, 'weekly_loss_pct': 5.0, 'timeframe': 'M15',
               'sl_atr': 1.5, 'tp_atr': 3.0, 'engine': 'pro', 'session_filter': True, 'session_start': 7, 'session_end': 20,
               'strategies': ['pullback', 'breakout', 'trend'], 'max_currency_exposure': 2, 'interval_sec': 30,
               'floor_pct': 8.0, 'lock_pct': 50.0, 'news_filter': True, 'auto_retune': True, 'self_pause': True}


def settings_with_defaults(s):
    out = {**fx.DEFAULTS, **PRO_DEFAULTS, **(s or {})}
    out['strategies'] = [x for x in (out.get('strategies') or []) if x in STRATEGIES] or ['pullback', 'breakout', 'trend']
    return out


# ----------------------------------------------------------------------------- extra indicators
def sma(values, n):
    out, run = [], 0.0
    for i, v in enumerate(values):
        run += v
        if i >= n: run -= values[i - n]
        out.append(run / min(i + 1, n))
    return out


def stdev(values, n, means):
    out = []
    for i in range(len(values)):
        lo = max(0, i - n + 1); w = values[lo:i + 1]; m = means[i]
        out.append(math.sqrt(sum((x - m) ** 2 for x in w) / len(w)))
    return out


def adx(highs, lows, closes, n=14):
    size = len(closes); out = [0.0] * size
    if size < n * 2 + 2: return out
    tr, pdm, mdm = [0.0], [0.0], [0.0]
    for i in range(1, size):
        up, dn = highs[i] - highs[i - 1], lows[i - 1] - lows[i]
        pdm.append(up if up > dn and up > 0 else 0.0); mdm.append(dn if dn > up and dn > 0 else 0.0)
        tr.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    atr_s, p_s, m_s = sum(tr[1:n + 1]), sum(pdm[1:n + 1]), sum(mdm[1:n + 1])
    dxs = []
    for i in range(n + 1, size):
        atr_s = atr_s - atr_s / n + tr[i]; p_s = p_s - p_s / n + pdm[i]; m_s = m_s - m_s / n + mdm[i]
        pdi = 100 * p_s / atr_s if atr_s else 0; mdi = 100 * m_s / atr_s if atr_s else 0
        dx = 100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi else 0
        dxs.append(dx)
        if len(dxs) == n: out[i] = sum(dxs) / n
        elif len(dxs) > n: out[i] = (out[i - 1] * (n - 1) + dx) / n
    return out


def htf_trend(bars, factor, period):
    """+1 / -1 / 0 per bar from a higher timeframe made by grouping `factor` bars (no look-ahead: only finished groups)."""
    out = [0] * len(bars)
    if not bars: return out
    closes, ema_v, k, last_close, prev_ema = [], None, 2 / (period + 1), None, None
    for i, b in enumerate(bars):
        if i and i % factor == 0:                       # a higher-timeframe bar finished at bar i-1
            c = bars[i - 1]['c']; closes.append(c)
            prev_ema = ema_v
            ema_v = c if ema_v is None else c * k + ema_v * (1 - k)
            last_close = c
        if ema_v is not None and prev_ema is not None and len(closes) >= period // 2:
            out[i] = 1 if last_close > ema_v and ema_v >= prev_ema else -1 if last_close < ema_v and ema_v <= prev_ema else 0
    return out


def indicators(bars, s):
    closes = [b['c'] for b in bars]; highs = [b['h'] for b in bars]; lows = [b['l'] for b in bars]
    ind = fx.indicators(bars, s)
    ind['ema200'] = fx.ema(closes, 200)
    ind['adx'] = adx(highs, lows, closes, s['adx_period'])
    mid = sma(closes, s['bb_period']); sd = stdev(closes, s['bb_period'], mid)
    ind['bb_mid'] = mid; ind['bb_up'] = [m + s['bb_dev'] * d for m, d in zip(mid, sd)]; ind['bb_lo'] = [m - s['bb_dev'] * d for m, d in zip(mid, sd)]
    ind['atr_avg'] = sma(ind['atr'], 50)
    ind['htf'] = htf_trend(bars, int(s['htf_factor']), int(s['htf_ema']))
    n = int(s['donchian'])
    ind['dc_hi'] = [max(highs[max(0, i - n):i]) if i else highs[0] for i in range(len(bars))]
    ind['dc_lo'] = [min(lows[max(0, i - n):i]) if i else lows[0] for i in range(len(bars))]
    return ind


def in_session(t, s):
    if not s.get('session_filter'): return True
    h = time.gmtime(t).tm_hour
    a, b = int(s['session_start']), int(s['session_end'])
    return a <= h < b if a < b else (h >= a or h < b)


def signal(ind, bars, i, s, strategies=None):
    """(side, atr, sl_dist, tp_dist, strategy, reason) on CLOSED bar i, or (None, atr, 0, 0, '', why_not)."""
    warm = max(s['ema_slow'], 60, s['donchian'] + 2, s['adx_period'] * 2 + 2, s['htf_factor'] * s['htf_ema'] // 2)
    a = ind['atr'][i] if i < len(ind['atr']) else 0
    if i < warm or a <= 0: return None, a, 0, 0, '', 'warm-up'
    if not in_session(bars[i]['t'], s): return None, a, 0, 0, '', 'session'
    c, ef, es, r, ad, h = bars[i]['c'], ind['ef'], ind['es'], ind['rsi'], ind['adx'][i], ind['htf'][i]
    sl_d, tp_d = a * s['sl_atr'], a * s['tp_atr']
    for st in (strategies or s['strategies']):
        if st == 'pullback' and ad >= s['adx_trend'] and h != 0:
            if h > 0 and ef[i] > es[i] and c > es[i] and bars[i]['l'] <= ef[i] < c and 40 <= r[i] <= 62 and r[i] > r[i - 1]:
                return 'buy', a, sl_d, tp_d, st, f'up-trend pullback to EMA{s["ema_fast"]} (ADX {ad:.0f}, RSI {r[i]:.0f}, HTF up)'
            if h < 0 and ef[i] < es[i] and c < es[i] and bars[i]['h'] >= ef[i] > c and 38 <= r[i] <= 60 and r[i] < r[i - 1]:
                return 'sell', a, sl_d, tp_d, st, f'down-trend pullback to EMA{s["ema_fast"]} (ADX {ad:.0f}, RSI {r[i]:.0f}, HTF down)'
        if st == 'breakout' and ind['atr'][i] > ind['atr_avg'][i] and h != 0:
            if h > 0 and c > ind['dc_hi'][i] and bars[i - 1]['c'] <= ind['dc_hi'][i - 1]:
                return 'buy', a, sl_d, tp_d, st, f'{s["donchian"]}-bar high breakout, volatility rising, HTF up'
            if h < 0 and c < ind['dc_lo'][i] and bars[i - 1]['c'] >= ind['dc_lo'][i - 1]:
                return 'sell', a, sl_d, tp_d, st, f'{s["donchian"]}-bar low breakout, volatility rising, HTF down'
        if st == 'trend' and ad >= s['adx_range']:
            if ef[i - 1] <= es[i - 1] and ef[i] > es[i] and r[i] >= s['rsi_buy'] and h >= 0:
                return 'buy', a, sl_d, tp_d, st, f'EMA{s["ema_fast"]}/{s["ema_slow"]} cross up, RSI {r[i]:.0f}'
            if ef[i - 1] >= es[i - 1] and ef[i] < es[i] and r[i] <= s['rsi_sell'] and h <= 0:
                return 'sell', a, sl_d, tp_d, st, f'EMA{s["ema_fast"]}/{s["ema_slow"]} cross down, RSI {r[i]:.0f}'
        if st == 'reversion' and ad < s['adx_range']:
            mid = ind['bb_mid'][i]
            if c < ind['bb_lo'][i] and r[i] < 30 and mid - c > a * 0.5:
                return 'buy', a, a * 1.2, mid - c, st, f'range: below lower Bollinger, RSI {r[i]:.0f}, target middle band'
            if c > ind['bb_up'][i] and r[i] > 70 and c - mid > a * 0.5:
                return 'sell', a, a * 1.2, c - mid, st, f'range: above upper Bollinger, RSI {r[i]:.0f}, target middle band'
    return None, a, 0, 0, '', 'no setup'


def currencies(symbol):
    s = ''.join(ch for ch in symbol.upper() if ch.isalpha())[:6]
    return (s[:3], s[3:6]) if len(s) >= 6 else (s, '')


def exposure_ok(positions, symbol, side, limit):
    """No more than `limit` open trades leaning the same way on one currency (long EUR / short USD ...)."""
    lean = {}
    for p in positions:
        b, q = currencies(p['symbol']); d = 1 if p['side'] == 'buy' else -1
        lean[b] = lean.get(b, 0) + d
        if q: lean[q] = lean.get(q, 0) - d
    b, q = currencies(symbol); d = 1 if side == 'buy' else -1
    if abs(lean.get(b, 0) + d) > limit: return False
    if q and abs(lean.get(q, 0) - d) > limit: return False
    return True


def manage(p, price, s, spec):
    """Breakeven and trailing stop for an open position (paper or backtest). Returns a note when the stop moved."""
    risk = p.get('risk_dist') or abs(p['entry'] - p['sl']) or 0
    if risk <= 0: return ''
    move = (price - p['entry']) if p['side'] == 'buy' else (p['entry'] - price)
    r_now = move / risk; note = ''
    digits = spec.get('digits', 5)
    if r_now >= s['breakeven_r'] and not p.get('be'):
        p['sl'] = round(p['entry'] + (risk * 0.05 if p['side'] == 'buy' else -risk * 0.05), digits); p['be'] = True; note = 'stop moved to breakeven'
    if r_now >= s['trail_start_r'] and p.get('atr'):
        trail = price - s['trail_atr'] * p['atr'] if p['side'] == 'buy' else price + s['trail_atr'] * p['atr']
        if (p['side'] == 'buy' and trail > p['sl']) or (p['side'] == 'sell' and trail < p['sl']):
            p['sl'] = round(trail, digits); note = 'trailing stop moved up'
    p['r_max'] = max(p.get('r_max', 0), round(r_now, 2))
    return note


def cost(lots, spec, s):
    return round((spec.get('spread_price', 0) * fx.value_per_price(spec) * lots) + s.get('commission_per_lot', 0) * lots, 2)


# ----------------------------------------------------------------------------- backtest
def backtest(bars, s, spec=None, symbol='', strategies=None, start=0, end=None):
    s = settings_with_defaults(s); spec = spec or {}
    end = len(bars) - 1 if end is None else min(end, len(bars) - 1)
    bal = float(s['start_balance']); peak = bal; max_dd = 0.0
    pos, trades, eq, cool = None, [], [], -1
    ind = indicators(bars, s)
    for i in range(max(1, start), end):
        b = bars[i]
        if pos:
            hit = None
            if pos['side'] == 'buy':
                if b['l'] <= pos['sl']: hit = min(pos['sl'], b['o']) if b['o'] < pos['sl'] else pos['sl']
                elif b['h'] >= pos['tp']: hit = pos['tp']
            else:
                if b['h'] >= pos['sl']: hit = max(pos['sl'], b['o']) if b['o'] > pos['sl'] else pos['sl']
                elif b['l'] <= pos['tp']: hit = pos['tp']
            if hit is not None:
                gross = fx.pnl(pos['side'], pos['entry'], hit, pos['lots'], spec); net = round(gross - cost(pos['lots'], spec, s), 2)
                bal += net
                r_mult = round(((hit - pos['entry']) if pos['side'] == 'buy' else (pos['entry'] - hit)) / pos['risk_dist'], 2)
                trades.append({**pos, 'exit': hit, 'exit_t': b['t'], 'pnl': net, 'r': r_mult})
                if net < 0: cool = i + int(s['cooldown_bars'])
                pos = None; peak = max(peak, bal); max_dd = max(max_dd, (peak - bal) / peak * 100 if peak else 0)
                eq.append({'t': b['t'], 'equity': round(bal, 2)})
            else:
                manage(pos, b['c'], s, spec)
        if pos is None and i >= cool:
            side, a, sl_d, tp_d, st, why = signal(ind, bars, i, s, strategies)
            if side and spec.get('spread_price', 0) > a * s['max_spread_atr']: side = None
            if side:
                nxt = bars[i + 1]; entry = nxt['o']
                lots = fx.lots_for(bal * s['risk_pct'] / 100, sl_d, spec)
                if lots > 0:
                    pos = {'symbol': symbol, 'side': side, 'entry': entry, 'lots': lots, 't': nxt['t'], 'strategy': st, 'reason': why,
                           'atr': a, 'risk_dist': sl_d, 'sl': entry - sl_d if side == 'buy' else entry + sl_d,
                           'tp': entry + tp_d if side == 'buy' else entry - tp_d}
    return stats(trades, float(s['start_balance']), bal, max_dd, symbol, eq, bars, start, end)


def stats(trades, start_bal, bal, max_dd, symbol='', eq=None, bars=None, start=0, end=None):
    wins = [t for t in trades if t['pnl'] > 0]; losses = [t for t in trades if t['pnl'] <= 0]
    gp, gl = sum(t['pnl'] for t in wins), -sum(t['pnl'] for t in losses)
    streak = worst = 0
    for t in trades:
        streak = streak + 1 if t['pnl'] <= 0 else 0; worst = max(worst, streak)
    by = {}
    for t in trades:
        k = t.get('strategy') or '-'; d = by.setdefault(k, {'trades': 0, 'wins': 0, 'net': 0.0})
        d['trades'] += 1; d['wins'] += t['pnl'] > 0; d['net'] = round(d['net'] + t['pnl'], 2)
    rs = [t.get('r') for t in trades if t.get('r') is not None]
    return {'symbol': symbol, 'trades': len(trades), 'wins': len(wins), 'losses': len(losses),
            'win_rate': round(len(wins) * 100 / len(trades), 1) if trades else 0,
            'profit_factor': round(gp / gl, 2) if gl > 0 else (99 if gp > 0 else 0),
            'net': round(bal - start_bal, 2), 'return_pct': round((bal - start_bal) * 100 / start_bal, 2) if start_bal else 0,
            'max_drawdown_pct': round(max_dd, 2), 'final_balance': round(bal, 2),
            'expectancy_r': round(sum(rs) / len(rs), 2) if rs else 0, 'avg_win': round(gp / len(wins), 2) if wins else 0,
            'avg_loss': round(-gl / len(losses), 2) if losses else 0, 'worst_losing_streak': worst, 'by_strategy': by,
            'equity': (eq or [])[-400:], 'last_trades': trades[-30:],
            'from': bars[start]['t'] if bars else None, 'to': bars[end]['t'] if bars and end is not None and end < len(bars) else None}


CANDIDATES = [(('pullback',), 1.5, 2.0), (('pullback',), 2.0, 2.0), (('pullback', 'breakout'), 1.5, 2.0), (('breakout',), 1.5, 2.5),
              (('breakout',), 2.0, 2.0), (('trend',), 1.5, 2.0), (('trend',), 2.0, 2.5), (('reversion',), 1.2, 1.0),
              (('pullback', 'breakout', 'trend'), 1.5, 2.0), (('pullback', 'trend'), 2.0, 1.5)]


def tune(bars, s, spec=None, symbol='', split=0.7, progress=None):
    """Pick the best strategy set + stop/target for one symbol. Must win on the IN-sample (first 70%) AND on the unseen
    OUT-of-sample (last 30%). Returns a profile; profile['trade'] is False when nothing is robust (then the bot skips it)."""
    s = settings_with_defaults(s)
    cut = int(len(bars) * split)
    rows = []
    for n, (strats, sl, rr) in enumerate(CANDIDATES):
        if progress: progress(n, len(CANDIDATES))
        t = dict(s, sl_atr=sl, tp_atr=round(sl * rr, 2))
        ins = backtest(bars, t, spec, symbol, list(strats), 0, cut)
        oos = backtest(bars, t, spec, symbol, list(strats), cut, len(bars) - 1)
        ok = (ins['trades'] >= 20 and ins['profit_factor'] >= 1.15 and oos['trades'] >= 8 and oos['profit_factor'] >= 1.1
              and oos['net'] > 0 and ins['max_drawdown_pct'] < 20 and oos['max_drawdown_pct'] < 15)
        score = min(ins['profit_factor'], oos['profit_factor']) * (1 if ok else 0) - oos['max_drawdown_pct'] / 100
        rows.append({'strategies': list(strats), 'sl_atr': sl, 'tp_atr': round(sl * rr, 2), 'ok': ok, 'score': round(score, 3),
                     'in': {k: ins[k] for k in ('trades', 'win_rate', 'profit_factor', 'return_pct', 'max_drawdown_pct')},
                     'out': {k: oos[k] for k in ('trades', 'win_rate', 'profit_factor', 'return_pct', 'max_drawdown_pct')}})
    rows.sort(key=lambda r: -r['score'])
    best = rows[0] if rows and rows[0]['ok'] else None
    prof = {'symbol': symbol, 'trade': bool(best), 'tuned_at': time.time(), 'bars': len(bars), 'timeframe': s['timeframe'],
            'tested': rows[:6]}
    if best:
        prof.update(strategies=best['strategies'], sl_atr=best['sl_atr'], tp_atr=best['tp_atr'], in_sample=best['in'], out_sample=best['out'])
    else:
        prof['why'] = 'No strategy was profitable on both parts of the history (first 70% and the unseen last 30%), so this symbol will not be traded.'
    return prof


def profile_settings(s, symbol):
    p = (s.get('profiles') or {}).get(symbol)
    if not p: return s, None
    if not p.get('trade'): return s, p
    return dict(s, strategies=p['strategies'], sl_atr=p['sl_atr'], tp_atr=p['tp_atr']), p


# ----------------------------------------------------------------------------- live paper step
def floor_level(ledger, s):
    """The equity line the account may never go below: start - floor_pct, raised by lock_pct of every new profit peak."""
    start = ledger.get('floor_base') or ledger['start_balance']; peak = max(ledger.get('peak_equity', start), start)
    base = start * (1 - s['floor_pct'] / 100)
    # the lock starts only after a real profit (lock_after_pct, default 3%), so a tiny gain cannot stop the bot on the next small dip
    if s['lock_pct'] <= 0 or peak - start < start * s.get('lock_after_pct', 3.0) / 100:
        return round(base, 2)
    return round(max(base, start + (peak - start) * s['lock_pct'] / 100), 2)


def _close(ledger, p, price, reason, now, s, spec=None):
    gross = fx.pnl(p['side'], p['entry'], price, p['lots'], spec or p.get('_spec') or {})
    net = round(gross - s.get('commission_per_lot', 0) * p['lots'], 2)
    ledger['balance'] = round(ledger['balance'] + net, 2)
    if p in ledger['positions']: ledger['positions'].remove(p)
    r_mult = round(((price - p['entry']) if p['side'] == 'buy' else (p['entry'] - price)) / (p.get('risk_dist') or 1), 2)
    ledger['closed'].append({**{k: v for k, v in p.items() if k not in ('price', 'floating', '_spec')}, 'exit': price, 'exit_time': now,
                             'pnl': net, 'reason': reason, 'r': r_mult})
    ledger['closed'] = ledger['closed'][-1000:]
    return net, r_mult


def update_pauses(ledger, s, say=lambda m: None):
    """Self-correction: a symbol+strategy that keeps losing on LIVE paper (enough trades) is paused automatically."""
    if not s.get('self_pause'): return
    groups = {}
    for c in ledger.get('closed') or []:
        if c.get('strategy') and c.get('r') is not None:
            groups.setdefault(f"{c['symbol']}|{c['strategy']}", []).append(c)
    paused = ledger.setdefault('paused', {})
    for key, rows in groups.items():
        rows = rows[-40:]
        if key in paused or len(rows) < int(s['pause_min_trades']): continue
        exp = sum(r['r'] for r in rows) / len(rows)
        gp = sum(r['pnl'] for r in rows if r['pnl'] > 0); gl = -sum(r['pnl'] for r in rows if r['pnl'] <= 0)
        pf = gp / gl if gl else 99
        if exp < -0.05 and pf < 0.9:
            paused[key] = {'at': time.time(), 'trades': len(rows), 'expectancy_r': round(exp, 2), 'pf': round(pf, 2)}
            say(f'Learned: {key.replace("|", " / ")} lost over {len(rows)} trades ({exp:+.2f}R), so it is paused. The next re-tune checks it again.')


def insights(closed, min_n=8):
    """Plain facts the bot has learned from its own paper trades (by symbol x strategy, by session, by weekday)."""
    out = []
    def line(label, rows):
        if len(rows) < min_n: return None
        exp = sum(r.get('r') or 0 for r in rows) / len(rows); wr = sum(1 for r in rows if r['pnl'] > 0) * 100 / len(rows)
        return {'label': label, 'trades': len(rows), 'expectancy_r': round(exp, 2), 'win_rate': round(wr), 'good': exp > 0.05, 'bad': exp < -0.05}
    groups = {}
    for c in closed:
        h = time.gmtime(c.get('time') or c.get('exit_time') or 0).tm_hour
        sess = 'Asia' if h < 7 else 'London' if h < 12 else 'London+NY' if h < 16 else 'New York' if h < 21 else 'night'
        for key in (f"{c.get('symbol')} · {c.get('strategy') or 'old'}", f"{c.get('symbol')} · {sess}", f"strategy {c.get('strategy') or 'old'}",
                    'day ' + time.strftime('%A', time.gmtime(c.get('time') or 0))):
            groups.setdefault(key, []).append(c)
    for k, rows in groups.items():
        x = line(k, rows)
        if x and (x['good'] or x['bad']): out.append(x)
    out.sort(key=lambda x: -abs(x['expectancy_r']) * math.sqrt(x['trades']))
    return out[:20]


def paper_step(ledger, s, symbol, bars, tick, spec, now=None, log=None, tf_seconds=900, news=None):
    """PRO paper step for one symbol (mutates ledger). bars include the still-forming last bar.
    news(symbol, now) -> blocking event or None."""
    s = settings_with_defaults(s)
    now = now or time.time(); say = log or (lambda m: None)
    day = time.strftime('%Y-%m-%d', time.gmtime(now)); week = time.strftime('%Y-%W', time.gmtime(now))
    if ledger.get('day') != day: ledger['day'] = day; ledger['day_start_balance'] = ledger['balance']
    if ledger.get('week') != week: ledger['week'] = week; ledger['week_start_balance'] = ledger['balance']
    ledger.setdefault('peak_equity', ledger['balance'])
    for p in [x for x in ledger['positions'] if x['symbol'] == symbol]:
        price = tick['bid'] if p['side'] == 'buy' else tick['ask']
        p['price'] = price; p['floating'] = fx.pnl(p['side'], p['entry'], price, p['lots'], spec)
        hit = None
        if p['side'] == 'buy':
            if price <= p['sl']: hit = 'SL'
            elif price >= p['tp']: hit = 'TP'
        else:
            if price >= p['sl']: hit = 'SL'
            elif price <= p['tp']: hit = 'TP'
        if hit:
            if hit == 'SL': exit_price = price if (p['side'] == 'buy' and price < p['sl']) or (p['side'] == 'sell' and price > p['sl']) else p['sl']
            else: exit_price = p['tp']
            if hit == 'SL' and p.get('be'): hit = 'BE/Trail'
            net, r_mult = _close(ledger, p, exit_price, hit, now, s, spec)
            if net < 0: ledger.setdefault('cooldown', {})[symbol] = now + s['cooldown_bars'] * tf_seconds
            say(f'{symbol} {p["side"].upper()} closed ({hit}) {net:+.2f} ({r_mult:+.1f}R)')
            update_pauses(ledger, s, say)
        else:
            note = manage(p, price, s, spec)
            if note: say(f'{symbol}: {note} (SL {p["sl"]})')
    for p in ledger['positions']:
        if p['symbol'] == symbol: p['_spec'] = {k: spec.get(k) for k in ('tick_value', 'tick_size', 'contract_size')}
    floating = sum(x.get('floating', 0) for x in ledger['positions'])
    equity = ledger['balance'] + floating
    ledger['peak_equity'] = max(ledger['peak_equity'], equity)
    ledger['floor'] = floor_level(ledger, s)
    if ledger.get('halt') == 'floor': return
    if equity <= ledger['floor']:                        # the line: close everything, stop new trades
        for p in list(ledger['positions']):
            _close(ledger, p, p.get('price') or p['entry'], 'Floor', now, s)
        ledger['halt'] = 'floor'
        say(f'Equity {equity:,.2f} reached the floor ({ledger["floor"]:,.2f}): all paper trades closed and the bot stopped. Review, then press "Reset guard".')
        return
    dd = (ledger['peak_equity'] - equity) / ledger['peak_equity'] * 100 if ledger['peak_equity'] else 0
    if dd >= s['max_dd_pct']:
        if ledger.get('halt') != 'dd': ledger['halt'] = 'dd'; say(f'Drawdown {dd:.1f}% (limit {s["max_dd_pct"]}%): no new trades. Review, then press "Reset guard".')
        return
    if ledger.get('halt') == 'dd': return
    if ledger['day_start_balance'] - ledger['balance'] >= ledger['day_start_balance'] * s['daily_loss_pct'] / 100:
        if ledger.get('halted_day') != day: ledger['halted_day'] = day; say(f'Daily loss limit ({s["daily_loss_pct"]}%) reached: no new trades today.')
        return
    if ledger.get('week_start_balance', ledger['balance']) - ledger['balance'] >= ledger.get('week_start_balance', ledger['balance']) * s['weekly_loss_pct'] / 100:
        if ledger.get('halted_week') != week: ledger['halted_week'] = week; say(f'Weekly loss limit ({s["weekly_loss_pct"]}%) reached: no new trades this week.')
        return
    if len(bars) < 3 or any(x['symbol'] == symbol for x in ledger['positions']) or len(ledger['positions']) >= s['max_open']: return
    if ledger.get('cooldown', {}).get(symbol, 0) > now: return
    closed_t = bars[-2]['t']
    if ledger.setdefault('last_bar', {}).get(symbol) == closed_t: return
    ledger['last_bar'][symbol] = closed_t
    s2, prof = profile_settings(s, symbol)
    if prof and not prof.get('trade'): return
    paused = ledger.get('paused') or {}
    strats = [x for x in s2['strategies'] if f'{symbol}|{x}' not in paused]
    if not strats: return
    if news and s2.get('news_filter'):
        ev = news(symbol, now)
        if ev:
            if ledger.setdefault('news_note', {}).get(symbol) != ev.get('t'):
                ledger['news_note'][symbol] = ev.get('t'); say(f'{symbol}: no new trades around the news "{ev.get("title")}" ({ev.get("cur")}).')
            return
    hist = bars[:-1]
    side, a, sl_d, tp_d, st, why = signal(indicators(hist, s2), hist, len(hist) - 1, s2, strats)
    if not side: return
    spread = (tick['ask'] - tick['bid'])
    if spread > a * s2['max_spread_atr']:
        say(f'{symbol}: {st} signal skipped, spread too wide ({spread:.5f} > {s2["max_spread_atr"]} x ATR)'); return
    if not exposure_ok(ledger['positions'], symbol, side, int(s2['max_currency_exposure'])):
        say(f'{symbol}: {side} skipped, too many trades already lean on one currency'); return
    entry = tick['ask'] if side == 'buy' else tick['bid']
    lots = fx.lots_for(ledger['balance'] * s2['risk_pct'] / 100, sl_d, spec)
    if lots <= 0: return
    d = spec.get('digits', 5)
    pos = {'id': f'{symbol}-{int(now)}', 'symbol': symbol, 'side': side, 'entry': entry, 'lots': lots, 'time': now, 'strategy': st, 'reason': why,
           'atr': a, 'risk_dist': sl_d, 'risk_money': round(ledger['balance'] * s2['risk_pct'] / 100, 2),
           'sl': round(entry - sl_d if side == 'buy' else entry + sl_d, d), 'tp': round(entry + tp_d if side == 'buy' else entry - tp_d, d)}
    ledger['positions'].append(pos)
    say(f'{symbol} PAPER {side.upper()} {lots} lot @ {entry} [{st}] {why} (SL {pos["sl"]}, TP {pos["tp"]})')


def ledger_stats(ledger):
    closed = ledger.get('closed') or []
    eq = [e['equity'] for e in ledger.get('equity') or []]
    peak = dd = 0.0
    for v in eq:
        peak = max(peak, v); dd = max(dd, (peak - v) / peak * 100 if peak else 0)
    st = stats([dict(c, strategy=c.get('strategy') or 'old') for c in closed], ledger['start_balance'], ledger['balance'], dd)
    st.pop('equity', None); st.pop('last_trades', None)
    st['halt'] = ledger.get('halt') or ('day' if ledger.get('halted_day') == time.strftime('%Y-%m-%d', time.gmtime()) else '')
    st['peak_equity'] = round(ledger.get('peak_equity', ledger['balance']), 2)
    st['floor'] = ledger.get('floor'); st['paused'] = ledger.get('paused') or {}
    st['insights'] = insights(closed)
    return st
