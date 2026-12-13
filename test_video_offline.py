"""Offline regression for video routing. No external accounts, no network."""
import asyncio
import importlib.util
import os
import sys
import tempfile
import types as pytypes
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent

if 'telethon' not in sys.modules:
    stub = pytypes.ModuleType('telethon')
    class MediaPhoto: pass
    class MediaDocument: pass
    class MediaWebPage: pass
    class EntityTextUrl: pass
    class EntityUrl: pass
    fake_types = pytypes.ModuleType('telethon.types')
    fake_types.MessageMediaPhoto = MediaPhoto
    fake_types.MessageMediaDocument = MediaDocument
    fake_types.MessageMediaWebPage = MediaWebPage
    fake_types.MessageEntityTextUrl = EntityTextUrl
    fake_types.MessageEntityUrl = EntityUrl
    stub.TelegramClient = object
    stub.types = fake_types
    fake_sessions = pytypes.ModuleType('telethon.sessions')
    fake_sessions.StringSession = object
    sys.modules['telethon'] = stub
    sys.modules['telethon.types'] = fake_types
    sys.modules['telethon.sessions'] = fake_sessions

with tempfile.TemporaryDirectory() as tmpdir:
    os.environ.update(DATA_DIR=tmpdir, TG_CHANNEL='@na_ladoni_space',
                      VK_VIDEO_REQUIRE_SUBSCRIBERS='0',
                      VK_CHANNEL_ENABLED='1', VK_STORY_ENABLED='1',
                      VK_COMMENT_ON_POST='1', ALBUM_DELAY_SECONDS='8')
    sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location('skip_video_test', ROOT/'tg_to_both.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class Msg:
        def __init__(self, id, text, kind=None, group=None):
            self.id, self.raw_text, self.grouped_id = id, text, group
            self.date = datetime.now(timezone.utc)-timedelta(hours=2)
            self.entities = []
            self.file = pytypes.SimpleNamespace(mime_type=kind)
            if kind is None:
                self.media = None
            elif kind == 'preview':
                self.media = mod.types.MessageMediaWebPage.__new__(mod.types.MessageMediaWebPage)
            elif kind == 'photo':
                self.media = mod.types.MessageMediaPhoto.__new__(mod.types.MessageMediaPhoto)
            else:
                self.media = mod.types.MessageMediaDocument.__new__(mod.types.MessageMediaDocument)

    v266 = Msg(266,'Видео.mp4','video/mp4')
    t267 = Msg(267,'Обычная текстовая публикация')
    p268 = Msg(268,'Фото в смешанном альбоме','photo',group=29)
    v269 = Msg(269,'И видео в том же альбоме','video/mp4',group=29)
    t270 = Msg(270,'Новая запись после альбома')
    preview271 = Msg(271,'Ссылка: https://example.com','preview')
    audio272 = Msg(272,'С аудио','audio/mpeg')
    file273 = Msg(273,'С PDF','application/pdf')
    allmsg=[v266,t267,p268,v269,t270,preview271,audio272,file273]
    assert mod.skipped_batch_reason([v266]) is None
    assert mod.skipped_batch_reason([p268,v269]) is None
    assert mod.skipped_batch_reason([audio272]) == 'неподдерживаемое вложение'
    assert mod.skipped_batch_reason([file273]) == 'неподдерживаемое вложение'
    assert mod.skipped_batch_reason([t267]) is None
    assert mod.skipped_batch_reason([preview271]) is None
    photos=[Msg(1000+i,'',kind='photo',group=100) for i in range(11)]
    assert '10' in mod.skipped_batch_reason(photos)
    assert len(mod.batches(allmsg)) == 7

    class FakeVK:
        def __init__(self):
            self.posts=[]; self.comments=[]; self.channel=[]; self.attachments=[]; self.metadata=[]
        def post(self,text,attachments,guid):
            self.posts.append(text); self.attachments.append(attachments)
            return 500+len(self.posts)
        def comment(self,pid,guid):
            self.comments.append(pid)
            return 800+len(self.comments)
        def channel_post(self,text,attachments,guid):
            self.channel.append(text)
            return {'id':800+len(self.channel)}
        def upload_photo(self,*args,**kwargs):
            return 'photo-242330237_100'
        def ensure_video_ready(self, attachment): pass
        def upload_video(self,path,title,description,**kwargs):
            if mod.VK_VIDEO_REQUIRE_SUBSCRIBERS:
                raise RuntimeError('mock: VK did not confirm privacy')
            self.metadata.append((title,description))
            return 'video-242330237_'+str(path.stem)
    class FakeMAX:
        def __init__(self): self.posts=[]; self.attachments=[]
        def send(self,text,attachments):
            self.posts.append(text); self.attachments.append(attachments)
        def upload(self,*args,**kwargs):
            return {'type':args[1],'payload':{'token':args[0].stem}}
    class FakeTG:
        async def iter_messages(self,source,min_id,reverse):
            assert reverse
            for m in allmsg:
                if m.id>min_id: yield m
    async def fake_download(tg,batch,directory):
        files={}
        for m in mod.media_messages(batch):
            assert mod.is_photo(m) or mod.media_type(m)=='video'
            p=directory/(str(m.id)+('.jpg' if mod.is_photo(m) else '.mp4'))
            p.write_bytes(b'fake content '+str(m.id).encode()); files[m.id]=p
        return files
    mod.download_once = fake_download
    story_calls=[]
    async def fake_story(vk,batch,files):
        story_calls.append([m.id for m in batch if mod.is_photo(m)])
        mod.story_checkpoint_save(batch[-1].id)
    mod.publish_vk_story=fake_story
    vk,max_client=FakeVK(),FakeMAX()
    result=asyncio.run(mod.process_scan(FakeTG(),None,vk,max_client,265,265,265,265))
    assert result==(273,273,273,273),result
    assert mod.checkpoint_load()==273
    assert mod.read_max_last_id()==273
    assert mod.read_channel_last_id()==273
    assert mod.story_checkpoint_load()==273
    expected=['Видео.mp4','Обычная текстовая публикация','Фото в смешанном альбоме\n\nИ видео в том же альбоме','Новая запись после альбома','Ссылка:']
    assert vk.posts==expected, vk.posts
    assert max_client.posts==expected, max_client.posts
    assert vk.metadata == [('Видео.mp4','Видео.mp4'), ('Фото в смешанном альбоме','И видео в том же альбоме')], vk.metadata
    assert len(vk.comments)==5 and len(vk.channel)==5
    assert vk.attachments[0]==['video-242330237_266']
    assert vk.attachments[2]==['photo-242330237_100','video-242330237_269']
    assert [a['type'] for a in max_client.attachments[2]]==['image','video']
    assert mod.wall_post_for_batch([v266])['first_photo']==''
    assert mod.wall_post_for_batch([p268,v269])['first_photo']=='photo-242330237_100'
    assert mod.wall_post_for_batch([audio272]) is None
    assert not mod.story_checkpoint_read().get('pending')
    assert asyncio.run(mod.process_scan(FakeTG(),None,vk,max_client,*result))==result
    assert len(vk.posts)==5 and len(max_client.posts)==5
    print('PASS: video and mixed albums delivered, audio/files skipped, checkpoints and order preserved')
    # VK-only recovery must download video even when MAX has already delivered.
    mod.checkpoint_save(265)
    result=asyncio.run(mod.process_scan(FakeTG(),None,vk,max_client,265,273,273,273))
    assert result==(273,273,273,273)
    assert vk.attachments[5]==['video-242330237_266']
    assert len(max_client.posts)==5
    print('PASS: VK-only video retry after MAX delivery')
    # Strict privacy failure must prevent wall publication and preserve order.
    mod.VK_VIDEO_REQUIRE_SUBSCRIBERS=True
    mod.checkpoint_save(265)
    before=len(vk.posts)
    mx2=FakeMAX()
    mod.save_max_last_id(265)  # Simulate the independent MAX journal before delivery.
    result=asyncio.run(mod.process_scan(FakeTG(),None,vk,mx2,265,265,273,273))
    assert result==(265,273,273,273),result
    assert len(vk.posts)==before and mx2.posts==expected
    assert mod.checkpoint_load()==265
    print('PASS: privacy guard preserves ordered VK queue, MAX still delivers every post')
