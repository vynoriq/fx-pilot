"""The Pilot: settings, the paper-trading loop, backtests, auto-tune, safety checks and the optional AI review.

Paper trading only: every trade is simulated in a local ledger (paper.json). This program has no code that
sends an order to a broker.
"""
from __future__ import annotations

import collections
import json
import os
import re
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from . import engine as fx
from . import pro
from .feeds import DemoFeed, Mt5Feed
from .news import Calendar

APP_DEFAULTS = {'feed': 'demo', 'mt5_path': '', 'news_url': '', 'ai': 'off', 'ai_url': 'http://127.0.0.1:11434', 'ai_model': 'qwen3:8b'}


def home() -> Path:
    env = os.environ.get('FXPILOT_HOME')
    p = Path(env) if env else Path.home() / 'VynoriqFXPilot'
    p.mkdir(parents=True, exist_ok=True)
    return p


def atomic_json(path: Path, data) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.tmp-')
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def _num(v, lo, hi, label, cast=float):
    try:
        x = cast(v)
    except (TypeError, ValueError):
        raise ValueError(f'{label}: enter a number.') from None
    if not lo <= x <= hi:
        raise ValueError(f'{label}: between {lo} and {hi}.')
    return x


def parse_symbols(value):
    if isinstance(value, str):
        value = re.split(r'[\s,]+', value)
    syms = [v.strip() for v in (value or []) if isinstance(v, str) and v.strip()]
    for v in syms:
        if not re.fullmatch(r'[A-Za-z0-9._#\-]{2,30}', v):
            raise ValueError(f'Not a valid symbol: {v}')
    if not 1 <= len(syms) <= 12:
        raise ValueError('Use 1 to 12 symbols.')
    return syms


class Pilot:
    def __init__(self, folder: Path | None = None, feed=None, clock=time.time):
        self.dir = Path(folder or home())
        self.dir.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.lock = threading.RLock()
        self.log = collections.deque(maxlen=300)
        self.running = threading.Event()
        self.closing = threading.Event()
        self.thread = None
        self.status = {'state': 'stopped', 'error': '', 'last_tick': None}
        self.job = {'name': '', 'state': 'idle', 'message': '', 'progress': None, 'result': None}
        self.settings = pro.settings_with_defaults({**APP_DEFAULTS, **self._load('settings.json', {})})
        self.ledger = self._load('paper.json', None) or fx.new_ledger(self.settings['start_balance'])
        self.feed = feed or self._make_feed()
        self.news = Calendar(self.dir, self.settings.get('news_url') or '')
        self.last_checks = None

    # ---------------------------------------------------------------- files
    def _load(self, name, default):
        try:
            return json.loads((self.dir / name).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return default

    def _save(self, name, data):
        atomic_json(self.dir / name, data)

    def save_ledger(self):
        self._save('paper.json', self.ledger)

    def say(self, msg):
        self.log.appendleft({'t': self.clock(), 'msg': msg})

    def _make_feed(self):
        return Mt5Feed(self.settings.get('mt5_path', '')) if self.settings.get('feed') == 'mt5' else DemoFeed(self.clock)

    # ---------------------------------------------------------------- status
    def snapshot(self):
        with self.lock:
            out = {'settings': self.settings, 'running': self.running.is_set(), 'status': dict(self.status), 'job': dict(self.job),
                   'summary': fx.ledger_summary(self.ledger, self.clock()), 'positions': list(self.ledger['positions']),
                   'closed': list(reversed(self.ledger['closed'][-80:])), 'equity': self.ledger['equity'][-400:],
                   'log': list(self.log)[:100], 'timeframes': list(fx.TIMEFRAMES), 'strategies': list(pro.STRATEGIES),
                   'pro': pro.ledger_stats(self.ledger), 'profiles': self.settings.get('profiles') or {}, 'checks': self.last_checks,
                   'feed': self.feed.name, 'connected': bool(getattr(self.feed, 'connected', False)), 'feed_error': getattr(self.feed, 'error', ''),
                   'news': self.news.upcoming(self.settings['symbols']), 'news_error': self.news.error,
                   'diary': (self._load('knowledge.json', []) or [])[:6], 'reports': (self._load('reports.json', []) or [])[:10]}
        return out

    # ---------------------------------------------------------------- settings
    def update_settings(self, body: dict):
        s = dict(self.settings)
        if 'symbols' in body:
            s['symbols'] = parse_symbols(body['symbols'])
        if 'timeframe' in body:
            if body['timeframe'] not in fx.TIMEFRAMES:
                raise ValueError('Choose a timeframe.')
            s['timeframe'] = body['timeframe']
        num = (('ema_fast', 2, 200, int), ('ema_slow', 3, 400, int), ('rsi_period', 2, 50, int), ('rsi_buy', 1, 99, float),
               ('rsi_sell', 1, 99, float), ('atr_period', 2, 100, int), ('sl_atr', .2, 10, float), ('tp_atr', .2, 20, float),
               ('risk_pct', .05, 5, float), ('start_balance', 100, 10_000_000, float), ('max_open', 1, 20, int),
               ('daily_loss_pct', .5, 20, float), ('interval_sec', 5, 900, int), ('session_start', 0, 23, int), ('session_end', 1, 24, int),
               ('max_dd_pct', 2, 50, float), ('weekly_loss_pct', 1, 30, float), ('max_currency_exposure', 1, 6, int),
               ('commission_per_lot', 0, 50, float), ('max_spread_atr', .05, 2, float), ('breakeven_r', .3, 5, float),
               ('trail_start_r', .5, 10, float), ('trail_atr', .3, 6, float), ('cooldown_bars', 0, 50, int), ('floor_pct', 1, 50, float),
               ('lock_pct', 0, 90, float), ('news_before_min', 0, 240, int), ('news_after_min', 0, 240, int), ('retune_days', 3, 60, int),
               ('pause_min_trades', 10, 200, int))
        for k, lo, hi, cast in num:
            if k in body and body[k] not in (None, ''):
                s[k] = _num(body[k], lo, hi, k, cast)
        if s['ema_fast'] >= s['ema_slow']:
            raise ValueError('The fast EMA must be shorter than the slow EMA.')
        for k in ('session_filter', 'news_filter', 'auto_retune', 'self_pause'):
            if k in body:
                s[k] = body[k] is True
        if 'engine' in body:
            if body['engine'] not in ('pro', 'classic'):
                raise ValueError('Engine: pro or classic.')
            s['engine'] = body['engine']
        if 'strategies' in body:
            raw = body['strategies'] if isinstance(body['strategies'], list) else re.split(r'[\s,]+', str(body['strategies']))
            st = [x for x in raw if x in pro.STRATEGIES]
            if not st:
                raise ValueError('Pick at least one strategy: ' + ', '.join(pro.STRATEGIES))
            s['strategies'] = st
        if 'feed' in body:
            if body['feed'] not in ('demo', 'mt5'):
                raise ValueError('Price feed: demo or mt5.')
            s['feed'] = body['feed']
        if 'mt5_path' in body:
            path = str(body.get('mt5_path') or '').strip().strip('"')
            if path and not re.search(r'terminal64\.exe$', path, re.I):
                raise ValueError('The MT5 path must end with terminal64.exe (leave it empty to let MT5 find itself).')
            s['mt5_path'] = path[:400]
        if 'ai' in body:
            if body['ai'] not in ('off', 'ollama', 'openai'):
                raise ValueError('AI review: off, ollama or openai.')
            s['ai'] = body['ai']
        for k in ('ai_url', 'ai_model', 'news_url'):
            if k in body:
                s[k] = str(body[k] or '').strip()[:300]
        feed_changed = s.get('feed') != self.settings.get('feed') or s.get('mt5_path') != self.settings.get('mt5_path')
        if feed_changed:
            self.stop()
        with self.lock:
            self.settings = s
            self._save('settings.json', s)
            if feed_changed:
                self.feed = self._make_feed()
            self.news.url = s.get('news_url') or self.news.url
        return self.snapshot()

    # ---------------------------------------------------------------- loop
    def start(self, resume=False):
        if self.running.is_set():
            return
        with self.lock:
            if not self.feed.ensure():
                self.status.update(state='error', error=self.feed.error)
                if resume:
                    return
                raise ValueError(self.feed.error)
        self.running.set()
        self._save('state.json', {'running': True})
        self.status.update(state='running', error='')
        self.say(f'Paper trading started on the {"demo market" if self.feed.name == "demo" else "MT5 prices"}. No real order is ever sent.')
        self.thread = threading.Thread(target=self._loop, name='fxpilot-paper', daemon=True)
        self.thread.start()

    def stop(self):
        if self.running.is_set():
            self.say('Paper trading stopped.')
        self.running.clear()
        self._save('state.json', {'running': False})
        self.status.update(state='stopped')

    def step(self):
        """One pass over all symbols (the loop calls this every interval_sec)."""
        s = dict(self.settings)
        with self.lock:
            if not self.feed.ensure():
                raise fx.FxError(self.feed.error)
            news = None
            if s.get('engine', 'pro') == 'pro' and s.get('news_filter', True):
                self.news.refresh()
                news = lambda sym, now, s=s: self.news.blocked(sym, now, s.get('news_before_min', 30), s.get('news_after_min', 30))
            if s.get('engine', 'pro') == 'pro' and s.get('auto_retune', True):
                self._auto_retune(s)
            now = self.clock()
            for sym in s['symbols']:
                try:
                    spec, tick = self.feed.spec(sym), self.feed.tick(sym)
                    if s.get('engine', 'pro') == 'pro':
                        bars = self.feed.bars(sym, s['timeframe'], 800)
                        pro.paper_step(self.ledger, s, sym, bars, tick, spec, now=now, log=self.say,
                                       tf_seconds=fx.TF_MINUTES[s['timeframe']] * 60, news=news)
                    else:
                        bars = self.feed.bars(sym, s['timeframe'], max(s['ema_slow'] * 3, 250))
                        fx.paper_step(self.ledger, s, sym, bars, tick, spec, now=now, log=self.say)
                except fx.FxError as exc:
                    self.say(str(exc))
            summ = fx.ledger_summary(self.ledger, now)
            eq = self.ledger['equity']
            if not eq or now - eq[-1]['t'] >= 300:
                eq.append({'t': int(now), 'equity': summ['equity'], 'balance': summ['balance']})
                self.ledger['equity'] = eq[-2000:]
            self.save_ledger()
        self.status.update(state='running', error='', last_tick=self.clock())

    def _loop(self):
        errors = 0
        while self.running.is_set() and not self.closing.is_set():
            try:
                self.step()
                errors = 0
            except Exception as exc:
                errors += 1
                self.status.update(state='error', error=str(exc)[:300])
                self.say('Problem: ' + str(exc)[:200])
                if errors >= 10:
                    self.say('Repeated errors: the paper loop stopped. Check the price feed, then press Start.')
                    self.stop()
                    break
            self.closing.wait(self.settings['interval_sec'])

    # ---------------------------------------------------------------- actions
    def close_position(self, ident):
        with self.lock:
            pos = next((p for p in self.ledger['positions'] if p['id'] == ident), None)
            if pos is None:
                raise ValueError('That position was not found.')
            try:
                t = self.feed.tick(pos['symbol'])
                price = t['bid'] if pos['side'] == 'buy' else t['ask']
                spec = self.feed.spec(pos['symbol'])
            except Exception:
                price, spec = pos.get('price') or pos['entry'], pos.get('_spec') or {}
            net, _ = pro._close(self.ledger, pos, price, 'Manual', self.clock(), self.settings, spec)
            self.save_ledger()
        self.say(f'{pos["symbol"]} closed by hand {net:+.2f}')
        return self.snapshot()

    def reset(self):
        self.stop()
        with self.lock:
            self.ledger = fx.new_ledger(self.settings['start_balance'])
            self.save_ledger()
        self.say(f'Paper account reset to {self.settings["start_balance"]:,.0f}')
        return self.snapshot()

    def guard_reset(self):
        with self.lock:
            eq = self.ledger['balance'] + sum(p.get('floating', 0) for p in self.ledger['positions'])
            self.ledger.pop('halt', None)
            self.ledger['peak_equity'] = eq
            self.ledger['floor_base'] = eq
            self.save_ledger()
        self.say('Guard reset: new trades are allowed again.')
        return self.snapshot()

    def unpause(self, key):
        with self.lock:
            (self.ledger.get('paused') or {}).pop(str(key or ''), None)
            self.save_ledger()
        return self.snapshot()

    def safe_setup(self, body: dict):
        """Safe preset + the broker's symbol names + optional fresh balance, then Auto-tune."""
        s = dict(self.settings)
        s.update(pro.SAFE_PRESET)
        if body.get('symbols'):
            s['symbols'] = parse_symbols(body['symbols'])
        elif not s.get('symbols'):
            s['symbols'] = ['EURUSD', 'GBPUSD', 'USDJPY', 'XAUUSD']
        notes = []
        with self.lock:
            if self.feed.ensure():
                out = []
                for sym in s['symbols']:
                    try:
                        real = self.feed.resolve(sym)
                    except Exception:
                        real = None
                    if real:
                        out.append(real)
                        if real != sym:
                            notes.append(f'{sym} → {real}')
                    else:
                        notes.append(f'{sym} is not available, removed')
                s['symbols'] = out or s['symbols']
            bal = body.get('balance')
            if bal not in (None, ''):
                s['start_balance'] = _num(bal, 100, 10_000_000, 'Balance')
            self.settings = s
            self._save('settings.json', s)
            if bal not in (None, '') or body.get('reset') is True:
                self.ledger = fx.new_ledger(s['start_balance'])
                self.save_ledger()
                notes.append(f'New paper account: {s["start_balance"]:,.0f}')
        self.say('Safe setup: 0.5% risk per trade, 2% daily limit, 8% max drawdown, at most 3 trades, PRO engine. ' + '; '.join(notes))
        if body.get('tune', True) and getattr(self.feed, 'connected', False):
            try:
                self.run_job('tune', {'symbols': s['symbols'], 'bars': 8000})
            except ValueError as e:
                notes.append(str(e))
        return {'status': self.snapshot(), 'notes': notes}

    # ---------------------------------------------------------------- checks
    def checks(self):
        """Readiness list. ok: True, False, or None for a warning."""
        s, rows = self.settings, []
        add = lambda key, ok, title, detail='', fix='': rows.append({'key': key, 'ok': ok, 'title': title, 'detail': detail, 'fix': fix})
        with self.lock:
            conn = self.feed.ensure()
            try:
                acct = self.feed.account() if conn else None
            except Exception:
                acct = None
        if self.feed.name == 'demo':
            add('feed', None, 'Price feed', 'Demo market: made-up prices for learning and testing', '')
        else:
            add('feed', conn, 'MetaTrader 5 connected', (acct or {}).get('server') or self.feed.error or 'Open MT5 and log in', '' if conn else 'connect')
            if acct is not None:
                add('demo', True if acct.get('demo') else None, 'Account type',
                    'DEMO account' if acct.get('demo') else 'REAL account: only prices are read, trades are still paper', '')
        if conn:
            bad, renamed = [], {}
            with self.lock:
                for sym in s['symbols']:
                    try:
                        real = self.feed.resolve(sym)
                    except Exception:
                        real = None
                    if real is None:
                        bad.append(sym)
                    elif real != sym:
                        renamed[sym] = real
            detail = ('not found: ' + ', '.join(bad) if bad else '') + (' other names: ' + ', '.join(f'{a}→{b}' for a, b in renamed.items()) if renamed else '')
            add('symbols', not bad and not renamed, 'Symbols', detail or ', '.join(s['symbols']), 'setup' if bad or renamed else '')
            try:
                with self.lock:
                    t = self.feed.tick(s['symbols'][0])
                fresh = self.clock() - float(t.get('time') or 0) < 600
            except Exception:
                fresh = False
            add('market', True if fresh else None, 'Market open', 'live prices are coming in' if fresh else 'prices are old (weekend or market closed?); the bot waits', '')
        profs = s.get('profiles') or {}
        tuned = [k for k in s['symbols'] if k in profs and self.clock() - profs[k].get('tuned_at', 0) < 14 * 86400]
        trade = [k for k in tuned if profs[k].get('trade')]
        add('tuned', bool(trade) if len(tuned) == len(s['symbols']) else False, 'Auto-tune (backtest)',
            (f'{len(trade)}/{len(s["symbols"])} symbols are worth trading: ' + ', '.join(trade)) if tuned else 'not done yet', '' if tuned else 'tune')
        risky = s['risk_pct'] > 1 or s['daily_loss_pct'] > 3 or s.get('max_dd_pct', 10) > 15
        add('risk', not risky, 'Risk settings',
            f"{s['risk_pct']}% per trade · daily {s['daily_loss_pct']}% · max drawdown {s.get('max_dd_pct')}% · max {s['max_open']} trades", 'safe' if risky else '')
        add('engine', s.get('engine', 'pro') == 'pro', 'PRO engine', ', '.join(s['strategies']) if s.get('engine', 'pro') == 'pro' else 'classic engine', '' if s.get('engine', 'pro') == 'pro' else 'safe')
        add('awake', None, 'Computer stays on', 'The bot only runs while this computer is on and the app is open.', '')
        self.last_checks = {'rows': rows, 'ready': all(r['ok'] is not False for r in rows), 'at': self.clock()}
        return self.last_checks

    # ---------------------------------------------------------------- background jobs
    def run_job(self, name, params, wait=False):
        if self.job['state'] == 'running':
            raise ValueError('Another job is running. Wait for it to finish.')
        fn = {'backtest': self._job_backtest, 'tune': self._job_tune, 'review': self._job_review, 'learn': self._job_learn}.get(name)
        if not fn:
            raise ValueError('Unknown job.')
        self.job = {'name': name, 'state': 'running', 'message': 'Starting ...', 'progress': 0, 'result': None}

        def run():
            try:
                self.job['result'] = fn(params)
                self.job.update(state='done', message='Done', progress=100)
            except Exception as e:
                self.job.update(state='failed', message=str(e)[:300])
        t = threading.Thread(target=run, daemon=True)
        t.start()
        if wait:
            t.join()
        return dict(self.job)

    def _progress(self, msg, pr=None):
        self.job.update(message=msg, progress=pr)

    def _report(self, kind, title, data):
        rows = self._load('reports.json', []) or []
        rec = {'id': f'{kind}-{int(self.clock())}', 'kind': kind, 'title': title, 'at': self.clock(), 'data': data}
        rows.insert(0, rec)
        self._save('reports.json', rows[:40])
        return rec

    def _job_backtest(self, p):
        s = dict(self.settings, timeframe=p.get('timeframe') or self.settings['timeframe'])
        syms = parse_symbols(p['symbols']) if p.get('symbols') else s['symbols']
        bars_n = int(_num(p.get('bars', 5000), 300, 50000, 'Bars', int))
        results = []
        with self.lock:
            if not self.feed.ensure():
                raise ValueError(self.feed.error)
        for i, sym in enumerate(syms):
            self._progress(f'Backtest {i + 1}/{len(syms)}: {sym} ({bars_n} bars {s["timeframe"]}) ...', round(i * 100 / len(syms)))
            try:
                with self.lock:
                    spec, bars = self.feed.spec(sym), self.feed.bars(sym, s['timeframe'], bars_n)
                results.append(pro.backtest(bars, s, spec, sym) if s.get('engine', 'pro') == 'pro' else fx.backtest(bars, s, spec, sym))
            except fx.FxError as exc:
                results.append({'symbol': sym, 'error': str(exc)})
        rec = self._report('backtest', f'Backtest {s["timeframe"]}: ' + ', '.join(syms), {'feed': self.feed.name, 'results': results})
        return {'report_id': rec['id'], 'results': results}

    def _job_tune(self, p):
        s = dict(self.settings)
        profiles = dict(s.get('profiles') or {})
        syms = parse_symbols(p['symbols']) if p.get('symbols') else s['symbols']
        bars_n = int(_num(p.get('bars', 8000), 1500, 50000, 'Bars', int))
        out = []
        for i, sym in enumerate(syms):
            self._progress(f'Auto-tune {i + 1}/{len(syms)}: {sym}: 10 strategy sets on the first 70% and the unseen last 30% ...', round(i * 100 / len(syms)))
            try:
                with self.lock:
                    spec, bars = self.feed.spec(sym), self.feed.bars(sym, s['timeframe'], bars_n)
                prof = pro.tune(bars, s, spec, sym)
            except fx.FxError as exc:
                prof = {'symbol': sym, 'trade': False, 'why': str(exc), 'tuned_at': self.clock()}
            prof['tuned_at'] = self.clock()
            profiles[sym] = prof
            out.append(prof)
            self.say(f'Tune {sym}: ' + (f"✓ {'+'.join(prof['strategies'])}, SL {prof['sl_atr']}×ATR, TP {prof['tp_atr']}×ATR · profit factor on unseen data {prof['out_sample']['profit_factor']}"
                                        if prof.get('trade') else '✗ not traded: ' + prof.get('why', '')))
        with self.lock:
            self.settings = dict(self.settings, profiles=profiles)
            self._save('settings.json', self.settings)
        rec = self._report('tune', f'Auto-tune {s["timeframe"]}: ' + ', '.join(syms), {'profiles': out})
        return {'report_id': rec['id'], 'tradable': [x['symbol'] for x in out if x.get('trade')]}

    def _auto_retune(self, s):
        """Inside the loop: once every retune_days, re-test every symbol on fresh history."""
        profs = s.get('profiles') or {}
        oldest = min((profs.get(x, {}).get('tuned_at', 0) for x in s['symbols']), default=0)
        if self.clock() - oldest < float(s.get('retune_days', 7)) * 86400:
            return
        self.say('Re-tune: picking strategies again on fresh data, in case the market changed ...')
        new = dict(profs)
        for sym in s['symbols']:
            try:
                new[sym] = pro.tune(self.feed.bars(sym, s['timeframe'], 8000), s, self.feed.spec(sym), sym)
                new[sym]['tuned_at'] = self.clock()
                for k in [k for k in (self.ledger.get('paused') or {}) if k.startswith(sym + '|')]:
                    self.ledger['paused'].pop(k, None)
                self.say(f'Re-tune {sym}: ' + ('✓ ' + '+'.join(new[sym]['strategies']) if new[sym].get('trade') else '✗ not traded for now'))
            except Exception as exc:
                new.setdefault(sym, {})['tuned_at'] = self.clock()
                self.say(f'Re-tune {sym} failed: {str(exc)[:120]}')
        self.settings = dict(self.settings, profiles=new)
        self._save('settings.json', self.settings)
        self._diary(pro.insights(self.ledger.get('closed') or []), [], 're-tune')

    def _diary(self, facts, lessons, source):
        diary = self._load('knowledge.json', []) or []
        diary.insert(0, {'at': self.clock(), 'source': source, 'facts': facts[:12], 'lessons': lessons[:8]})
        self._save('knowledge.json', diary[:60])

    # ---------------------------------------------------------------- AI (optional, local by default)
    def ask_ai(self, system, user, max_tokens=1500):
        s = self.settings
        url = (s.get('ai_url') or '').rstrip('/')
        if s.get('ai') == 'ollama':
            body = {'model': s['ai_model'], 'stream': False, 'format': 'json', 'think': False, 'options': {'temperature': 0.2, 'num_predict': max_tokens},
                    'messages': [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}]}
            req = urllib.request.Request(url + '/api/chat', data=json.dumps(body).encode(), headers={'Content-Type': 'application/json'})
            with urllib.request.urlopen(req, timeout=600) as r:
                txt = (json.loads(r.read()).get('message') or {}).get('content') or ''
        elif s.get('ai') == 'openai':
            body = {'model': s['ai_model'], 'temperature': 0.2, 'max_tokens': max_tokens,
                    'messages': [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}]}
            h = {'Content-Type': 'application/json'}
            if os.environ.get('FXPILOT_AI_KEY'):
                h['Authorization'] = 'Bearer ' + os.environ['FXPILOT_AI_KEY']
            req = urllib.request.Request(url + '/chat/completions', data=json.dumps(body).encode(), headers=h)
            with urllib.request.urlopen(req, timeout=600) as r:
                txt = ((json.loads(r.read()).get('choices') or [{}])[0].get('message') or {}).get('content') or ''
        else:
            raise ValueError('AI review is off. Choose Ollama (local) or an OpenAI-compatible endpoint in Settings.')
        txt = re.sub(r'(?s)<think>.*?</think>', '', txt)
        a, b = txt.find('{'), txt.rfind('}')
        return json.loads(txt[a:b + 1]) if a >= 0 and b > a else {}

    def _job_review(self, p):
        with self.lock:
            closed = self.ledger['closed'][-60:]
            summ = fx.ledger_summary(self.ledger, self.clock())
            stats = pro.ledger_stats(self.ledger)
        if len(closed) < 3:
            raise ValueError('A review needs at least 3 closed trades.')
        system = ('You review a forex PAPER trading bot as a strict, careful risk manager. Never promise profit. Judge by expectancy '
                  '(R per trade), profit factor, drawdown, losing streaks and results per strategy and symbol, not by win rate alone. With fewer '
                  'than 50 closed trades say the sample is too small to conclude anything. Point out losing strategies or symbols and suggest '
                  'pausing them. Suggest at most 5 concrete setting changes, each to be re-tested with Auto-tune before use. Never suggest more '
                  'than 1% risk per trade, martingale, grid or averaging down. Answer as JSON: {"verdict": str, "strengths": [str], '
                  '"problems": [str], "setting_changes": [str], "risk_warning": str}.')
        user = json.dumps({'settings': {k: v for k, v in self.settings.items() if k not in ('mt5_path', 'profiles', 'ai_url', 'news_url')},
                           'summary': summ, 'stats': stats,
                           'trades': [{k: c.get(k) for k in ('symbol', 'side', 'lots', 'pnl', 'reason', 'strategy', 'r')} for c in closed]})
        self._progress('The AI is reviewing the trades ...')
        d = self.ask_ai(system, user)
        if not d:
            raise ValueError('The AI gave no answer. Check the AI settings.')
        self._diary(pro.insights(self.ledger.get('closed') or []), [str(x)[:300] for x in (d.get('problems') or []) + (d.get('setting_changes') or [])][:8], 'review')
        rec = self._report('review', 'AI review', {'review': d, 'summary': summ})
        return {'report_id': rec['id'], 'review': d}

    def _job_learn(self, p):
        with self.lock:
            closed = list(self.ledger.get('closed') or [])
            stats = pro.ledger_stats(self.ledger)
        facts, lessons = pro.insights(closed), []
        if len(closed) >= 10 and self.settings.get('ai') != 'off':
            old = [x for d in (self._load('knowledge.json', []) or [])[:5] for x in d.get('lessons', [])]
            system = ('You are the learning memory of a forex PAPER trading bot. From the statistics, write at most 6 short, specific lessons '
                      '(which symbol, strategy or session works or fails, with numbers). Keep earlier lessons that still hold and drop ones the new '
                      'data contradicts. With few trades say the evidence is weak. Never suggest more risk, martingale or grid. '
                      'Answer as JSON: {"lessons": [str]}.')
            self._progress('Learning from its own trades ...')
            d = self.ask_ai(system, json.dumps({'stats': stats, 'facts': facts, 'previous_lessons': old[:12]}), 1200)
            lessons = [str(x)[:300] for x in (d or {}).get('lessons', [])][:8]
        self._diary(facts, lessons, 'ai' if lessons else 'numbers')
        return {'facts': len(facts), 'lessons': lessons}
