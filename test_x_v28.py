"""X tests: fake transport, real persisted state, no external API calls."""
import asyncio
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import requests
import pytest
from PIL import Image
import x_autopost as x

@pytest.fixture
def root(tmp_path,monkeypatch):
    for k,v in {'X_CLIENT_ID':'test-id','X_CLIENT_SECRET':'test-secret','X_ACCESS_TOKEN':'test-access',
                'X_REFRESH_TOKEN':'test-refresh','X_DAILY_LIMIT':'5','X_MAX_VIDEO_MB':'100',
                'X_MAX_VIDEO_SECONDS':'140'}.items(): monkeypatch.setenv(k,v)
    return tmp_path

def response(status=200, data=None, empty=False):
    r=Mock(status_code=status,headers={},content=b'' if empty else b'{}')
    r.json.return_value=data
    return r

def active_client(root):
    http=Mock(); client=x.XClient(root,http)
    client.tokens.update(expires_at=time.time()+3600,scope=' '.join(x.SCOPES))
    return client,http

def test_refresh_rotation_survives_restart(root):
    http=Mock(); http.post.return_value=response(data={'access_token':'a2','refresh_token':'r2','expires_in':7200,'scope':' '.join(x.SCOPES)})
    c=x.XClient(root,http); c.ensure_token(media=True)
    http.post.assert_called_once()
    assert http.post.call_args.kwargs['data']['refresh_token']=='test-refresh'
    assert x.XClient(root,Mock()).tokens['refresh_token']=='r2'
    with patch.dict(os.environ,{'X_REFRESH_TOKEN':'new-authorization'}):
        assert x.XClient(root,Mock()).tokens['refresh_token']=='new-authorization'
    if os.name=='posix': assert c.path.stat().st_mode & 0o077 == 0

def test_media_permission_missing_fails_before_upload(root):
    c,h=active_client(root); c.tokens['scope']='tweet.read tweet.write users.read'
    with pytest.raises(x.XError,match='media.write'): c.upload(root/'test.jpg','image')
    h.request.assert_not_called()

def test_chunked_video_and_ready_poll(root):
    c,h=active_client(root); path=root/'test.mp4'; path.write_bytes(b'a'*(4*1024*1024+10))
    h.request.side_effect=[response(data={'data':{'id':'42'}}),response(empty=True),response(empty=True),
        response(data={'data':{'id':'42','processing_info':{'state':'pending','check_after_secs':1}}}),
        response(data={'data':{'id':'42','processing_info':{'state':'succeeded'}}}),response(201,{'data':{'id':'99'}})]
    with patch.object(x.time,'sleep'):
        assert c.upload(path,'video')=='42'
    assert c.publish('test',['42'])=='99'
    calls=h.request.call_args_list
    assert calls[0].args[1].endswith('/initialize')
    assert calls[0].kwargs['json']['media_category']=='tweet_video'
    assert calls[1].kwargs['data']['segment_index']=='0'
    assert len(calls[2].kwargs['files']['media'][1])==10
    assert calls[4].kwargs['params']=={'command':'STATUS','media_id':'42'}
    assert calls[-1].kwargs['json']=={'text':'test','media':{'media_ids':['42']}}

def test_failed_media_never_posts(root):
    c,h=active_client(root); path=root/'test.mp4'; path.write_bytes(b'abc')
    h.request.side_effect=[response(data={'data':{'id':'42'}}),response(empty=True),response(data={'data':{'id':'42','processing_info':{'state':'failed'}}})]
    with pytest.raises(x.XError,match='обработка'): c.upload(path,'video')
    assert h.request.call_count==3

def test_uncertain_send_does_not_repeat(root):
    c,h=active_client(root); h.request.side_effect=requests.Timeout('sensitive body')
    with pytest.raises(x.XUncertain) as err: c.publish('test',[])
    assert 'sensitive body' not in str(err.value)
    assert h.request.call_count==1
    q=x.XQueue(root,1); q.initialize(10); q.reserve(11,'uncertain'); q.failure(11,err.value)
    q=x.XQueue(root,1); assert not q.ready(); q.manual('confirm:11'); assert q.data['last_id']==11

def test_401_refresh_once(root):
    c,h=active_client(root); h.request.side_effect=[response(401),response(201,{'data':{'id':'123'}})]
    h.post.return_value=response(data={'access_token':'a2','refresh_token':'r2','expires_in':7200,'scope':' '.join(x.SCOPES)})
    assert c.publish('test',[])=='123'
    assert h.request.call_count==2
    assert h.request.call_args.kwargs['headers']['Authorization']=='Bearer a2'

def test_queue_budget_and_manual_retry(root):
    q=x.XQueue(root,1); q.initialize(100); q.limit=1; q.attempt(); assert not q.budget()
    q.reserve(101,'rejected'); q.manual('retry:101'); assert q.data['last_id']==100
    q.reserve(101,'uncertain'); q.manual('retry:101'); assert q.data['pending']['kind']=='uncertain'
    q.manual(''); q.manual('retry:101'); assert not q.data.get('pending')
    assert not x.XQueue(root,1).data.get('pending')
    with pytest.raises(x.XError): x.XQueue(root,2)

def test_text_and_photos(root):
    assert x.shorten('Привет, космос!')=='Привет, космос!'
    for text in ['космос '*100,'🌌'*200,'宇宙'*200]:
        assert sum(map(x.weight,x.shorten(text)))<=280
        assert x.shorten(text).endswith('…')
    a=root/'a.png'; b=root/'b.png'; Image.new('RGBA',(40,40),'red').save(a); Image.new('RGB',(40,40),'blue').save(b)
    out_a=x.image_jpg(a); out_b=x.image_jpg(b)
    assert out_a!=out_b and out_a.read_bytes()!=out_b.read_bytes()
    assert Image.open(out_a).format=='JPEG'

def fake_pipeline(batches,root):
    async def stream(messages):
        async for batch in messages: yield batch
    async def iter_messages(source,**kw):
        for batch in batches: yield batch
    pipe=SimpleNamespace(DATA_DIR=root, ALBUM_DELAY_SECONDS=12, POLL_SECONDS=5, stream_batches=stream,
        skipped_batch_reason=lambda b:None, telegram_text=lambda m:m.raw_text, media_messages=lambda b:[], media_type=lambda m:None)
    return pipe,SimpleNamespace(iter_messages=iter_messages)

def test_scan_checkpoint_and_budget(root):
    q=x.XQueue(root,1); q.initialize(10)
    c,h=active_client(root); h.request.return_value=response(201,{'data':{'id':'55'}})
    msg=SimpleNamespace(id=11,date=datetime.now(timezone.utc)-timedelta(minutes=1),raw_text='Космос')
    p,tg=fake_pipeline([[msg]],root)
    asyncio.run(x.scan(q,c,tg,1,p)); assert q.data['last_id']==11
    assert q.data['last_post_id']=='55' and q.data['attempts']==1
    asyncio.run(x.scan(q,c,tg,1,p)); assert h.request.call_count==1

def test_scan_failure_reserves_pending(root):
    q=x.XQueue(root,1); q.initialize(10)
    c,h=active_client(root); h.request.return_value=response(503)
    msg=SimpleNamespace(id=11,date=datetime.now(timezone.utc)-timedelta(minutes=1),raw_text='Космос')
    p,tg=fake_pipeline([[msg]],root)
    asyncio.run(x.scan(q,c,tg,1,p)); assert q.data['last_id']==10 and q.data['pending']['kind']=='uncertain'
    asyncio.run(x.scan(q,c,tg,1,p)); assert h.request.call_count==1

def test_bad_journal_is_not_reset(root):
    path=root/'last_x_id.json'; path.write_text('broken')
    with pytest.raises(x.XError): x.XQueue(root,1)
    assert path.read_text()=='broken'
