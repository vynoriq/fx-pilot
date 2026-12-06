"""Economic calendar: no new paper trades shortly before and after high-impact news (rate decisions, CPI, jobs data).

The calendar is a public weekly JSON feed (set "news_url" in settings to use another one with the same shape:
[{"date": ISO time, "title", "country": currency code, "impact": "High"|"Medium"|"Low"}]). It is cached on disk.
When the feed cannot be reached the last cache is used, and with no cache the filter simply does nothing:
the bot never stops because a calendar is offline.
"""
from __future__ import annotations

import json
import time
import urllib.request
from datetime import datetime
from pathlib import Path

DEFAULT_URL = 'https://nfs.faireconomy.media/ff_calendar_thisweek.json'
AFFECTS = {'XAU': ('USD',), 'XAG': ('USD',), 'BTC': ('USD',), 'ETH': ('USD',), 'US30': ('USD',), 'NAS': ('USD',), 'SPX': ('USD',)}


def _ts(s):
    try:
        return datetime.fromisoformat(str(s)).timestamp()
    except (TypeError, ValueError):
        return None


class Calendar:
    def __init__(self, folder, url: str = DEFAULT_URL, fetch=None):
        self.file = Path(folder) / 'news.json'
        self.url = url or DEFAULT_URL
        self.fetch = fetch or self._fetch
        self.events, self.loaded, self.error = [], 0.0, ''
        try:
            d = json.loads(self.file.read_text(encoding='utf-8'))
            self.events, self.loaded = d.get('events') or [], d.get('at') or 0
        except (OSError, ValueError):
            pass

    def _fetch(self):
        req = urllib.request.Request(self.url, headers={'User-Agent': 'FXPilot/1.0'})
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read(3_000_000))

    def refresh(self, max_age: float = 6 * 3600) -> bool:
        if time.time() - self.loaded < max_age and self.events:
            return False
        try:
            raw = self.fetch()
            ev = []
            for e in raw if isinstance(raw, list) else []:
                t = _ts(e.get('date'))
                if t:
                    ev.append({'t': t, 'title': str(e.get('title') or '')[:80], 'cur': str(e.get('country') or '').upper()[:4],
                               'impact': str(e.get('impact') or '')})
            self.events, self.loaded, self.error = ev, time.time(), ''
            self.file.write_text(json.dumps({'at': self.loaded, 'events': ev}), encoding='utf-8')
            return True
        except Exception as e:   # offline: keep the cache, try again in 30 minutes
            self.error = str(e)[:160]
            self.loaded = time.time() - max_age + 1800
            return False

    @staticmethod
    def currencies(symbol):
        s = ''.join(ch for ch in symbol.upper() if ch.isalpha())
        for k, v in AFFECTS.items():
            if s.startswith(k):
                return (k,) + v
        return (s[:3], s[3:6]) if len(s) >= 6 else (s,)

    def blocked(self, symbol, now=None, before_min=30, after_min=30, impacts=('High',)):
        """The high-impact event that blocks new trades on this symbol right now, or None."""
        now = now or time.time()
        cur = self.currencies(symbol)
        for e in self.events:
            if e['impact'] in impacts and e['cur'] in cur and e['t'] - before_min * 60 <= now <= e['t'] + after_min * 60:
                return e
        return None

    def upcoming(self, symbols, now=None, hours=48, impacts=('High',)):
        now = now or time.time()
        cur = set()
        for s in symbols:
            cur.update(self.currencies(s))
        return [e for e in sorted(self.events, key=lambda e: e['t'])
                if e['impact'] in impacts and e['cur'] in cur and now - 1800 <= e['t'] <= now + hours * 3600][:12]
