"""Offline regression: no real credentials, no network."""
import asyncio, base64, importlib.util, json, os, sys, tempfile, time, types, zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
stub=types.ModuleType('telethon'); stub.types=types.ModuleType('telethon.types')
for name in ('MessageMediaPhoto','MessageMediaDocument','MessageMediaWebPage','MessageEntityTextUrl','MessageEntityUrl'):
    setattr(stub.types,name,type(name,(),{}))
stub.TelegramClient=object; sessions=types.ModuleType('telethon.sessions'); sessions.StringSession=object
sys.modules.update({'telethon':stub,'telethon.types':stub.types,'telethon.sessions':sessions})
def packed(cookie, extra=''):
    cmd=f"curl 'https://login.vk.ru/?act=web_token' -b '{cookie}' --data-raw 'version=1&app_id=123' {extra}"
    return base64.b64encode(zlib.compress(cmd.encode())).decode()
class Response:
    def __init__(self, payload, status=200): self.payload=payload; self.status_code=status
    def json(self): return self.payload
    def raise_for_status(self): pass
class HTTP:
    def __init__(self,*responses): self.responses=list(responses); self.calls=[]
    def post(self,url,**kw):
        assert kw.get('allow_redirects') is False
        self.calls.append(url)
        assert self.responses, 'Unexpected HTTP request'
        return self.responses.pop(0)
with tempfile.TemporaryDirectory() as folder:
    os.environ.update(DATA_DIR=folder,TG_BOT_TOKEN='',VK_USER_TOKEN='',VK_GROUP_TOKEN='FAKE-GROUP',VK_CURL_FILE='',VK_CURL_ZB64=packed('fake=one'),VK_CHANNEL_ENABLED='1',VK_STORY_ENABLED='1')
    spec=importlib.util.spec_from_file_location('stable',Path(__file__).with_name('tg_to_both.py')); m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    def stopped(f):
        try: f()
        except m.VKAuthPaused: return
        raise AssertionError('expected a safe stop')
    v=m.VK(); auth=HTTP(Response({'type':'okay','data':{'access_token':'FAKE-ACCESS','expires':time.time()+7200}})); v.web_auth._session=auth
    assert v.user_token()=='FAKE-ACCESS'; assert v.user_token()=='FAKE-ACCESS'; assert len(auth.calls)==1
    assert v.web_auth._valid_until-time.monotonic()>7000
    v.http=HTTP(Response({'error':{'error_code':5,'error_msg':'SECRET-DO-NOT-LOG'}}))
    stopped(lambda:v.method('photos.getWallUploadServer')); assert len(auth.calls)==1 and len(v.http.calls)==1
    stopped(lambda:v.channel_post('test',[],'guid')); assert len(auth.calls)==1
    state=m.VK_AUTH_STATE.read_text(); assert 'FAKE' not in state and 'fake=one' not in state and 'SECRET' not in state
    # Same session with differently formatted curl remains blocked after restart.
    os.environ['VK_CURL_ZB64']=packed('fake=one','--compressed'); v=m.VK(); v.web_auth._session=HTTP(); stopped(v.user_token)
    # MAX independent, wall/channel/story checkpoints untouched.
    msg=types.SimpleNamespace(id=101,raw_text='test',grouped_id=None,date=datetime.now(timezone.utc)-timedelta(hours=1),entities=[],media=None)
    class TG:
        async def iter_messages(self,source,min_id,reverse):
            if msg.id>min_id: yield msg
    class MAX:
        def __init__(self):self.posts=[]
        def send(self,text,attachments):self.posts.append(text)
    m.checkpoint_save(100); mx=MAX()
    assert asyncio.run(m.process_scan(TG(),None,v,mx,100,100,100,100))==(100,101,100,100)
    assert mx.posts==['test'] and m.checkpoint_load()==100
    # New credentials after manual account recovery; one attempt on temporary error.
    os.environ['VK_CURL_ZB64']=packed('fake=two'); v=m.VK(); assert not m.vk_auth_backoff_remaining()
    v.web_auth._session=HTTP(Response({},429)); stopped(v.user_token); assert len(v.web_auth._session.calls)==1
    v=m.VK(); assert m.vk_auth_backoff_remaining()>0; v.web_auth._session=HTTP(); stopped(v.user_token)
    m.VK_AUTH_BLOCK['until']=time.time()-1; v.web_auth._session=HTTP(Response({'type':'okay','data':{'access_token':'FAKE-NEW','expires':time.time()+3600}})); assert v.user_token()=='FAKE-NEW'
    v.check_upload_status(500); assert not m.vk_auth_backoff_remaining()
    v.check_upload_status(503); assert not m.vk_auth_backoff_remaining()
    print('PASS: story CDN 5xx does not pause wall API')
    # Explicit web login denial is persistent and does not log server body.
    os.environ['VK_CURL_ZB64']=packed('fake=three'); v=m.VK(); v.web_auth._session=HTTP(Response({'type':'fail','error_info':'SECRET-DO-NOT-LOG'})); stopped(v.user_token)
    assert json.loads(m.VK_AUTH_STATE.read_text())['until'] is None
    assert 'SECRET' not in m.VK_AUTH_STATE.read_text()
    print('PASS: expiry-aware cache; no forced refresh; persistent stop; same curl identity; MAX independent; new credentials; 429 cooldown; no secrets')
