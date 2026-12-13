"""Local OAuth 2.0 PKCE authorization for the owner's X account. Python stdlib only."""
import base64
import getpass
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

CALLBACK = 'http://127.0.0.1:8765/callback'
SCOPES = 'tweet.read tweet.write users.read media.write offline.access'
TOKEN_URL = 'https://api.x.com/2/oauth2/token'

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs): return None

def authorize(client_id, secret):
    verifier = secrets.token_urlsafe(64)
    state = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    url = 'https://x.com/i/oauth2/authorize?' + urllib.parse.urlencode({
        'response_type':'code','client_id':client_id,'redirect_uri':CALLBACK,
        'scope':SCOPES,'state':state,'code_challenge':challenge,'code_challenge_method':'S256'})
    result = {}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def do_GET(self):
            parsed=urllib.parse.urlsplit(self.path)
            query=urllib.parse.parse_qs(parsed.query)
            received=query.get('state',[''])[0]
            valid=parsed.path=='/callback' and hmac.compare_digest(received.encode(),state.encode())
            code=query.get('code',[''])[0] if valid else ''
            if valid: result.update(code=code, done=True)
            self.send_response(200 if code else 400)
            self.send_header('Content-Type','text/plain; charset=utf-8')
            self.send_header('Cache-Control','no-store')
            self.send_header('Referrer-Policy','no-referrer')
            self.end_headers(); self.wfile.write(b'Return to PowerShell. No credentials are shown here.' if code else b'Invalid or denied callback.')
    with HTTPServer(('127.0.0.1',8765),Handler) as server:
        server.timeout=1
        print('Opening X authorization in your browser. Select YOUR account.')
        if not webbrowser.open(url): print(url)
        until=time.monotonic()+300
        while not result.get('done') and time.monotonic()<until: server.handle_request()
    if not result.get('code'): raise RuntimeError('Authorization denied or timed out')
    body=urllib.parse.urlencode({'grant_type':'authorization_code','code':result['code'],
        'redirect_uri':CALLBACK,'code_verifier':verifier}).encode()
    auth=base64.b64encode((client_id+':'+secret).encode()).decode()
    req=urllib.request.Request(TOKEN_URL,data=body,headers={'Authorization':'Basic '+auth,
        'Content-Type':'application/x-www-form-urlencoded'},method='POST')
    try:
        with urllib.request.build_opener(NoRedirect()).open(req,timeout=25) as response:
            tokens=json.load(response)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f'Token exchange HTTP {exc.code}') from None
    if not set(SCOPES.split()).issubset(set(tokens.get('scope','').split())):
        raise RuntimeError('Required OAuth scopes not granted')
    values={'X_ENABLED':'1','X_CLIENT_ID':client_id,'X_CLIENT_SECRET':secret,
            'X_ACCESS_TOKEN':tokens['access_token'],'X_REFRESH_TOKEN':tokens['refresh_token'],'X_DAILY_LIMIT':'5'}
    if any(not isinstance(v,str) or not v or any(c in v for c in '\r\n\0') for v in values.values()):
        raise RuntimeError('Invalid token response')
    return values

def main():
    out=Path('x_credentials.env')
    if out.exists():
        print('Move the existing x_credentials.env to a secure location first.'); return 1
    client_id=input('Client ID: ').strip()
    secret=getpass.getpass('Client Secret (hidden): ').strip()
    if not client_id or not secret: print('Both keys required.'); return 1
    try:
        values=authorize(client_id,secret)
        fd=os.open(out,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w',encoding='utf-8') as f:
            for k,v in values.items(): f.write(f'{k}={v}\n')
        print('SUCCESS! x_credentials.env created locally. Copy values to Deplexo, then store securely or delete. Never upload this file.')
        return 0
    except Exception as exc:
        print('ERROR:',str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__)
        return 1

if __name__=='__main__': raise SystemExit(main())
