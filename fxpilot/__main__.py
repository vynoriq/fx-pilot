"""Command line.

  python -m fxpilot                           start the screen on http://127.0.0.1:3230
  python -m fxpilot serve [--port N] [--no-browser]
  python -m fxpilot backtest [SYMBOLS] [--bars N] [--timeframe M15]   backtest with the current settings and feed
"""
from __future__ import annotations

import argparse
import json
import sys

from . import __version__


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='fxpilot', description='Vynoriq FX Pilot ' + __version__ + ' (paper trading only)')
    sub = ap.add_subparsers(dest='cmd')
    s = sub.add_parser('serve')
    s.add_argument('--port', type=int, default=3230)
    s.add_argument('--no-browser', action='store_true')
    b = sub.add_parser('backtest')
    b.add_argument('symbols', nargs='?', default='')
    b.add_argument('--bars', type=int, default=5000)
    b.add_argument('--timeframe', default='')
    a = ap.parse_args(argv)
    if a.cmd in (None, 'serve'):
        from .server import serve
        serve(getattr(a, 'port', 3230), not getattr(a, 'no_browser', False))
        return 0
    from .pilot import Pilot
    p = Pilot()
    job = p.run_job('backtest', {'symbols': a.symbols or None, 'bars': a.bars, 'timeframe': a.timeframe or None}, wait=True)
    if job['state'] != 'done':
        print(job['message'])
        return 1
    for r in job['result']['results']:
        if r.get('error'):
            print(f"{r['symbol']}: {r['error']}")
            continue
        print(json.dumps({k: r[k] for k in ('symbol', 'trades', 'win_rate', 'profit_factor', 'return_pct', 'max_drawdown_pct', 'expectancy_r')}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
