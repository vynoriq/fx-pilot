"""python -m unittest discover -s tests   (standard library only; no MetaTrader, no network)"""
import json
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from fxpilot import engine as fx
from fxpilot import pro
from fxpilot.feeds import DemoFeed
from fxpilot.news import Calendar
from fxpilot.pilot import Pilot, parse_symbols

SPEC = {'tick_value': 1.0, 'tick_size': 0.00001, 'contract_size': 100000, 'volume_min': 0.01, 'volume_max': 50, 'volume_step': 0.01, 'digits': 5, 'spread_price': 0.0001}
T0 = 1_780_000_000


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


class IndicatorTests(unittest.TestCase):
    def test_ema_rsi_atr(self):
        self.assertEqual(fx.ema([1, 1, 1], 3), [1, 1, 1])
        self.assertEqual(fx.rsi(list(range(1, 40)))[-1], 100.0)
        self.assertAlmostEqual(fx.atr([2, 2], [1, 1], [1.5, 1.5], 2)[-1], 1.0)

    def test_lot_size_and_pnl(self):
        # $100 risk with a 0.0010 stop on EURUSD (1 lot = $100,000 per 1.0) is 1.0 lot
        self.assertEqual(fx.lots_for(100, 0.001, SPEC), 1.0)
        self.assertEqual(fx.pnl('buy', 1.1000, 1.1010, 1.0, SPEC), 100.0)
        self.assertEqual(fx.pnl('sell', 1.1000, 1.1010, 0.5, SPEC), -50.0)

    def test_currency_exposure(self):
        pos = [{'symbol': 'EURUSD', 'side': 'buy'}, {'symbol': 'GBPUSD', 'side': 'buy'}]
        self.assertFalse(pro.exposure_ok(pos, 'AUDUSD', 'buy', 2))   # a third "short USD"
        self.assertTrue(pro.exposure_ok(pos, 'USDJPY', 'buy', 2))    # long USD balances it


class DemoFeedTests(unittest.TestCase):
    def test_history_matches_live_price(self):
        feed = DemoFeed(Clock(T0 + 3600 * 10 + 125))
        bars = feed.bars('EURUSD', 'M15', 50)
        self.assertEqual(len(bars), 50)
        self.assertTrue(all(b['l'] <= min(b['o'], b['c']) and b['h'] >= max(b['o'], b['c']) for b in bars))
        self.assertEqual(bars[-1]['c'], feed.tick('EURUSD')['bid'])
        self.assertEqual(bars[-1]['t'] % 900, 0)

    def test_same_on_every_run(self):
        self.assertEqual(DemoFeed(Clock()).bars('XAUUSD', 'H1', 20), DemoFeed(Clock()).bars('XAUUSD', 'H1', 20))

    def test_unknown_symbol(self):
        with self.assertRaises(fx.FxError):
            DemoFeed(Clock()).spec('ABCXYZ')


class ProTests(unittest.TestCase):
    def setUp(self):
        self.feed = DemoFeed(Clock())
        self.bars = self.feed.bars('GBPUSD', 'M15', 3000)
        self.spec = self.feed.spec('GBPUSD')

    def test_backtest_is_consistent(self):
        r = pro.backtest(self.bars, {'start_balance': 10000}, self.spec, 'GBPUSD')
        self.assertGreater(r['trades'], 0)
        self.assertAlmostEqual(r['final_balance'] - 10000, r['net'], places=1)
        self.assertEqual(r['wins'] + r['losses'], r['trades'])

    def test_tune_needs_unseen_profit(self):
        prof = pro.tune(self.bars, {'start_balance': 10000}, self.spec, 'GBPUSD')
        if prof['trade']:
            self.assertGreater(prof['out_sample']['profit_factor'], 1.1)
        else:
            self.assertIn('why', prof)

    def test_floor_closes_everything(self):
        led = fx.new_ledger(10000)
        led['positions'] = [{'id': 'x', 'symbol': 'GBPUSD', 'side': 'buy', 'entry': 1.3, 'lots': 10, 'sl': 1.0, 'tp': 2.0, 'risk_dist': .3}]
        msgs = []
        tick = {'bid': 1.2, 'ask': 1.2001}
        pro.paper_step(led, {'floor_pct': 8}, 'GBPUSD', self.bars, tick, self.spec, now=T0, log=msgs.append)
        self.assertEqual(led['positions'], [])
        self.assertEqual(led.get('halt'), 'floor')
        self.assertTrue(any('floor' in m for m in msgs))

    def test_breakeven_and_trail(self):
        p = {'side': 'buy', 'entry': 1.0, 'sl': 0.99, 'risk_dist': 0.01, 'atr': 0.005}
        s = pro.settings_with_defaults({})
        self.assertIn('breakeven', pro.manage(p, 1.0101, s, self.spec))
        self.assertGreater(p['sl'], 1.0)
        pro.manage(p, 1.03, s, self.spec)
        self.assertAlmostEqual(p['sl'], 1.03 - s['trail_atr'] * 0.005, places=5)


class NewsTests(unittest.TestCase):
    def test_blocks_around_high_impact(self):
        d = tempfile.mkdtemp()
        try:
            cal = Calendar(d, fetch=lambda: [{'date': '2026-05-01T12:30:00+00:00', 'title': 'Jobs report', 'country': 'USD', 'impact': 'High'},
                                             {'date': '2026-05-01T12:30:00+00:00', 'title': 'Small thing', 'country': 'EUR', 'impact': 'Low'}])
            cal.refresh()
            t = cal.events[0]['t']
            self.assertEqual(cal.blocked('EURUSD', t - 600)['title'], 'Jobs report')
            self.assertEqual(cal.blocked('XAUUSD', t + 600)['title'], 'Jobs report')
            self.assertIsNone(cal.blocked('EURGBP', t))
            self.assertIsNone(cal.blocked('EURUSD', t + 3 * 3600))
        finally:
            shutil.rmtree(d, ignore_errors=True)


class PilotTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.clock = Clock()
        self.p = Pilot(self.dir, DemoFeed(self.clock), self.clock)
        self.p.news.refresh = lambda *a, **k: False

    def tearDown(self):
        self.p.closing.set()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_settings_validation(self):
        with self.assertRaises(ValueError):
            self.p.update_settings({'risk_pct': 50})
        with self.assertRaises(ValueError):
            self.p.update_settings({'ema_fast': 60, 'ema_slow': 50})
        with self.assertRaises(ValueError):
            parse_symbols('EUR/USD;rm')
        s = self.p.update_settings({'symbols': 'EURUSD, XAUUSD', 'risk_pct': '0.5'})['settings']
        self.assertEqual((s['symbols'], s['risk_pct']), (['EURUSD', 'XAUUSD'], 0.5))

    def test_paper_loop_over_a_day(self):
        self.p.update_settings({'symbols': 'EURUSD, GBPUSD, XAUUSD', 'news_filter': False, 'auto_retune': False, 'session_filter': False})
        for _ in range(24 * 4):          # one step per 15-minute bar for a day
            self.p.step()
            self.clock.t += 900
        snap = self.p.snapshot()
        self.assertGreater(len(snap['closed']) + len(snap['positions']), 0)
        led = json.loads((self.dir / 'paper.json').read_text())
        self.assertEqual(round(led['balance'], 2), snap['summary']['balance'])
        self.assertTrue(all(c['reason'] in ('SL', 'TP', 'BE/Trail', 'Floor', 'Manual') for c in snap['closed']))

    def test_jobs_and_checks(self):
        j = self.p.run_job('backtest', {'symbols': 'EURUSD', 'bars': 1500}, wait=True)
        self.assertEqual(j['state'], 'done', j['message'])
        j = self.p.run_job('tune', {'symbols': 'EURUSD', 'bars': 2000}, wait=True)
        self.assertEqual(j['state'], 'done', j['message'])
        self.assertIn('EURUSD', self.p.settings['profiles'])
        rows = {r['key']: r for r in self.p.checks()['rows']}
        self.assertIsNone(rows['feed']['ok'])
        j = self.p.run_job('review', {}, wait=True)
        self.assertEqual(j['state'], 'failed')   # needs closed trades and an AI


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from http.server import ThreadingHTTPServer
        from fxpilot.server import make_handler
        cls.dir = Path(tempfile.mkdtemp())
        cls.p = Pilot(cls.dir, DemoFeed(Clock()), Clock())
        cls.httpd = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(cls.p))
        cls.base = f'http://127.0.0.1:{cls.httpd.server_address[1]}'
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def post(self, path, body, header=True):
        h = {'Content-Type': 'application/json', **({'X-FXPilot': '1'} if header else {})}
        try:
            with urllib.request.urlopen(urllib.request.Request(self.base + path, data=json.dumps(body).encode(), headers=h)) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b'{}')

    def test_header_required(self):
        self.assertEqual(self.post('/api/start', {}, header=False)[0], 403)

    def test_status_and_reset_needs_confirm(self):
        with urllib.request.urlopen(self.base + '/api/status') as r:
            self.assertEqual(json.loads(r.read())['feed'], 'demo')
        self.assertEqual(self.post('/api/reset', {})[0], 400)
        self.assertEqual(self.post('/api/reset', {'confirmed': True})[0], 200)


if __name__ == '__main__':
    unittest.main()
