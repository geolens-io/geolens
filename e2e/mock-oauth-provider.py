import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

CLIENT_ID = os.environ['MOCK_OAUTH_CLIENT_ID']
CLIENT_SECRET = os.environ['MOCK_OAUTH_CLIENT_SECRET']
EMAIL = os.environ.get('MOCKATOO_TEST_EMAIL', 'e2e-local@example.invalid')
AUTH_CODE = 'local-code'
TOKEN = 'local-token'

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == '/authorize':
            q = parse_qs(parsed.query)
            if q.get('client_id', [''])[0] != CLIENT_ID:
                self.send_error(400, 'invalid client')
                return
            self.form(q)
            return
        if parsed.path == '/userinfo':
            self.json({'id': 'local-e2e-user', 'login': 'local-e2e-user', 'email': EMAIL, 'name': 'Local E2E User', 'avatar_url': ''}); return
        self.send_error(404)

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == '/authorize':
            length = int(self.headers.get('content-length', 0))
            body = parse_qs(self.rfile.read(length).decode())
            redirect = body['redirect_uri'][0]
            location = redirect + ('&' if '?' in redirect else '?') + urlencode({'code': AUTH_CODE, 'state': body.get('state', [''])[0]})
            self.send_response(302); self.send_header('Location', location); self.end_headers(); return
        if parsed.path != '/token': self.send_error(404); return
        length = int(self.headers.get('content-length', 0))
        body = parse_qs(self.rfile.read(length).decode())
        if body.get('client_id', [''])[0] != CLIENT_ID or body.get('client_secret', [''])[0] != CLIENT_SECRET or body.get('code', [''])[0] != AUTH_CODE:
            self.send_error(400, 'invalid grant'); return
        self.json({'access_token': TOKEN, 'token_type': 'bearer'})

    def form(self, query):
        fields = {'client_id': query.get('client_id', [''])[0], 'redirect_uri': query.get('redirect_uri', [''])[0], 'state': query.get('state', [''])[0]}
        hidden = ''.join(f'<input type="hidden" name="{key}" value="{value}">' for key, value in fields.items())
        data = ('<form method="post">' + hidden + '<input name="email"><input name="password" type="password"><button>Continue</button></form>').encode()
        self.send_response(200); self.send_header('Content-Type', 'text/html'); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)

    def json(self, value):
        data = json.dumps(value).encode()
        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
    def log_message(self, *_): pass

HTTPServer(('0.0.0.0', 9000), Handler).serve_forever()
