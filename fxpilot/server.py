"""Local screen and API on http://127.0.0.1:3230 (this computer only). POSTs need the header X-FXPilot: 1."""
from __future__ import annotations

import json
import mimetypes
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import __version__
from .pilot import Pilot

WEB = Path(__file__).resolve().parent / 'web'


def make_handler(pilot: Pilot):
    class Handler(BaseHTTPRequestHandler):
        server_version = 'FXPilot'

        def log_message(self, *a):
            pass

        def send(self, code, body, ctype='application/json; charset=utf-8'):
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=False, default=str).encode()
            elif isinstance(body, str):
                body = body.encode()
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def _local(self):
            return (self.headers.get('Host') or '').split(':')[0] in ('127.0.0.1', 'localhost')

        def do_GET(self):
            if not self._local():
                return self.send(403, {'error': 'local only'})
            path = urllib.parse.urlsplit(self.path).path
            if path in ('/', '/index.html'):
                return self.send(200, (WEB / 'index.html').read_bytes(), 'text/html; charset=utf-8')
            if path.startswith('/web/'):
                f = (WEB / path[5:]).resolve()
                if WEB in f.parents and f.is_file():
                    return self.send(200, f.read_bytes(), mimetypes.guess_type(f.name)[0] or 'application/octet-stream')
            if path == '/api/status':
                return self.send(200, {**pilot.snapshot(), 'version': __version__, 'home': str(pilot.dir)})
            self.send(404, {'error': 'not found'})

        def do_POST(self):
            if not self._local() or self.headers.get('X-FXPilot') != '1':
                return self.send(403, {'error': 'forbidden'})
            try:
                n = int(self.headers.get('Content-Length') or 0)
                if n > 200_000:
                    return self.send(413, {'error': 'too large'})
                b = json.loads(self.rfile.read(n) or b'{}')
                return self.send(200, self.route(urllib.parse.urlsplit(self.path).path, b))
            except (ValueError, KeyError, TypeError) as e:
                self.send(400, {'error': str(e)[:300]})
            except Exception as e:
                self.send(500, {'error': str(e)[:300]})

        def route(self, p, b):
            if p == '/api/settings':
                return pilot.update_settings(b)
            if p == '/api/start':
                pilot.start()
                return pilot.snapshot()
            if p == '/api/stop':
                pilot.stop()
                return pilot.snapshot()
            if p == '/api/reset':
                if b.get('confirmed') is not True:
                    raise ValueError('Confirm the reset.')
                return pilot.reset()
            if p == '/api/close':
                return pilot.close_position(b.get('id'))
            if p == '/api/guard_reset':
                return pilot.guard_reset()
            if p == '/api/unpause':
                return pilot.unpause(b.get('key'))
            if p == '/api/setup':
                return pilot.safe_setup(b)
            if p == '/api/check':
                return {'checks': pilot.checks()}
            if p in ('/api/backtest', '/api/tune', '/api/review', '/api/learn'):
                return pilot.run_job(p.rsplit('/', 1)[1], b)
            raise ValueError('unknown action')
    return Handler


def serve(port=3230, open_browser=True, pilot: Pilot | None = None):
    pilot = pilot or Pilot()
    if pilot._load('state.json', {}).get('running'):
        threading.Timer(3, lambda: pilot.start(resume=True)).start()
    httpd = ThreadingHTTPServer(('127.0.0.1', port), make_handler(pilot))
    url = f'http://127.0.0.1:{port}'
    print(f'FX Pilot {__version__} is running: {url}  (paper trading only; files in {pilot.dir})', flush=True)
    if open_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        pilot.closing.set()
        httpd.server_close()
