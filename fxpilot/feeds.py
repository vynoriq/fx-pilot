"""Where prices come from.

  Mt5Feed   your own MetaTrader 5 terminal (demo or real login) through the official MetaTrader5 Python
            package (Windows). No broker password is stored: the terminal must already be logged in.
            Only prices are read. No order is ever sent.
  DemoFeed  a made-up market that moves on its own (trends, ranges, quiet and busy hours). Use it to learn
            the app and test settings without MetaTrader. Its prices are NOT real.

Both give the same three things: spec(symbol), bars(symbol, timeframe, count) and tick(symbol).
"""
from __future__ import annotations

import hashlib
import math
import time

from .engine import TF_MINUTES, FxError


class Mt5Feed:
    name = 'mt5'

    def __init__(self, path: str = ''):
        self.path, self.mt5, self.connected, self.error = path, None, False, ''

    def load(self) -> bool:
        if self.mt5 is not None:
            return True
        try:
            import MetaTrader5 as mt5  # type: ignore
            self.mt5 = mt5
            return True
        except Exception:
            self.error = 'The MetaTrader5 Python package is not installed (pip install MetaTrader5, Windows only).'
            return False

    def connect(self) -> bool:
        if not self.load():
            return False
        ok = self.mt5.initialize(self.path) if self.path else self.mt5.initialize()
        if not ok:
            self.error = f'Could not connect to the MT5 terminal {self.mt5.last_error()}. Open MetaTrader 5 and log in to your account.'
            self.connected = False
            return False
        self.connected, self.error = True, ''
        return True

    def ensure(self) -> bool:
        if self.connected and self.mt5 is not None:
            try:
                if self.mt5.terminal_info() is not None:
                    return True
            except Exception:
                pass
        return self.connect()

    def account(self):
        a = self.mt5.account_info()
        if a is None:
            return None
        return {'server': a.server, 'currency': a.currency, 'balance': a.balance, 'equity': a.equity, 'leverage': a.leverage,
                'demo': a.trade_mode == getattr(self.mt5, 'ACCOUNT_TRADE_MODE_DEMO', 0)}

    def spec(self, symbol):
        info = self.mt5.symbol_info(symbol)
        if info is None:
            raise FxError(f'{symbol} was not found at your broker (check the name in Market Watch, e.g. EURUSD or XAUUSD.m).')
        if not info.visible:
            self.mt5.symbol_select(symbol, True)
        return {'tick_value': info.trade_tick_value, 'tick_size': info.trade_tick_size, 'contract_size': info.trade_contract_size,
                'volume_min': info.volume_min, 'volume_max': info.volume_max, 'volume_step': info.volume_step,
                'digits': info.digits, 'spread_price': info.spread * info.point}

    def bars(self, symbol, timeframe, count):
        tf = getattr(self.mt5, 'TIMEFRAME_' + timeframe)
        rates = self.mt5.copy_rates_from_pos(symbol, tf, 0, int(count))
        if rates is None or len(rates) == 0:
            raise FxError(f'No price history for {symbol} {self.mt5.last_error()}.')
        return [{'t': int(r['time']), 'o': float(r['open']), 'h': float(r['high']), 'l': float(r['low']), 'c': float(r['close'])} for r in rates]

    def tick(self, symbol):
        t = self.mt5.symbol_info_tick(symbol)
        if t is None:
            raise FxError(f'No live price for {symbol}.')
        return {'bid': t.bid, 'ask': t.ask, 'time': t.time}

    def resolve(self, symbol):
        """The broker's name for a symbol (EURUSD may be EURUSD.m or EURUSDm), or None."""
        if self.mt5.symbol_info(symbol) is not None:
            return symbol
        base = ''.join(ch for ch in symbol.upper() if ch.isalnum())
        names = [x.name for x in (self.mt5.symbols_get() or [])]
        hits = [n for n in names if ''.join(ch for ch in n.upper() if ch.isalnum()).startswith(base)]
        if not hits and base == 'XAUUSD':
            hits = [n for n in names if n.upper().startswith('GOLD')]
        return sorted(hits, key=len)[0] if hits else None


# ---------------------------------------------------------------- demo market
DEMO = {   # base price, digits, spread in price, value of 1.0 price move per lot (USD)
    'EURUSD': (1.08, 5, 0.00008, 100000.0), 'GBPUSD': (1.27, 5, 0.00012, 100000.0), 'AUDUSD': (0.66, 5, 0.0001, 100000.0),
    'USDJPY': (150.0, 3, 0.012, 100000.0 / 150), 'USDCHF': (0.88, 5, 0.00012, 100000.0 / 0.88), 'XAUUSD': (2350.0, 2, 0.25, 100.0),
}


def _noise(*parts) -> float:
    """Deterministic number in [-1, 1) from the inputs (same inputs, same number on every computer)."""
    h = hashlib.blake2b(':'.join(map(str, parts)).encode(), digest_size=8).digest()
    return int.from_bytes(h, 'big') / 2 ** 63 - 1


class DemoFeed:
    """A made-up market. Its price is a fixed function of time, so history and live prices always agree."""
    name = 'demo'
    connected = True
    error = ''

    def __init__(self, clock=time.time):
        self.clock = clock

    def ensure(self) -> bool:
        return True

    def account(self):
        return {'server': 'Demo market (made-up prices)', 'currency': 'USD', 'balance': None, 'equity': None, 'leverage': 100, 'demo': True}

    def resolve(self, symbol):
        return symbol if symbol.upper() in DEMO else None

    def _info(self, symbol):
        info = DEMO.get(symbol.upper())
        if not info:
            raise FxError(f'The demo market has {", ".join(DEMO)} only.')
        return info

    def spec(self, symbol):
        base, digits, spread, vpp = self._info(symbol)
        ts = 10 ** -digits
        return {'tick_value': vpp * ts, 'tick_size': ts, 'contract_size': 100.0 if symbol.upper() == 'XAUUSD' else 100000.0,
                'volume_min': 0.01, 'volume_max': 50.0, 'volume_step': 0.01, 'digits': digits, 'spread_price': spread}

    def _logp(self, symbol, minute: float) -> float:
        """Log price at a minute: slow waves make trends and ranges, small waves make swings."""
        k = sum(map(ord, symbol))
        x = 0.0
        for period, amp in ((40320, 0.045), (10080, 0.02), (2880, 0.009), (720, 0.004), (180, 0.0018), (45, 0.0008)):
            x += amp * math.sin(2 * math.pi * minute / period + k * 0.7 + period)
        return x

    def price(self, symbol, t: float) -> float:
        base, digits = self._info(symbol)[:2]
        m = t / 60
        busy = 1.0 + 0.8 * max(0.0, math.sin(math.pi * ((t / 3600) % 24 - 6) / 14))   # livelier in the day (UTC)
        wiggle = 0.00035 * busy * _noise(symbol, int(m))
        return round(base * math.exp(self._logp(symbol, m) + wiggle), digits)

    def bars(self, symbol, timeframe, count):
        tfm = TF_MINUTES[timeframe]
        now = self.clock()
        last = int(now // (tfm * 60)) * tfm * 60
        out = []
        steps = 6
        for i in range(int(count) - 1, -1, -1):
            t0 = last - i * tfm * 60
            t1 = min(t0 + tfm * 60, now) if i == 0 else t0 + tfm * 60
            pts = [self.price(symbol, t0 + (t1 - t0) * j / steps) for j in range(steps + 1)]
            out.append({'t': int(t0), 'o': pts[0], 'h': max(pts), 'l': min(pts), 'c': pts[-1]})
        return out

    def tick(self, symbol):
        now = self.clock()
        bid = self.price(symbol, now)
        spread = self._info(symbol)[2]
        return {'bid': bid, 'ask': round(bid + spread, self._info(symbol)[1]), 'time': now}
