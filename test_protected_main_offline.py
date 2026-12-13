"""Offline protected-mode tests for tg_to_both.py. No Telegram/VK/MAX connections."""
import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent

if 'telethon' not in sys.modules:
    stub = types.ModuleType('telethon')
    fake_types = types.ModuleType('telethon.types')
    class FakeMediaPhoto: pass
    class FakeMediaDocument: pass
    class FakeMediaWebPage: pass
    fake_types.MessageMediaPhoto = FakeMediaPhoto
    fake_types.MessageMediaDocument = FakeMediaDocument
    fake_types.MessageMediaWebPage = FakeMediaWebPage
    stub.TelegramClient = object
    stub.types = fake_types
    sessions = types.ModuleType('telethon.sessions')
    sessions.StringSession = object
    sys.modules.update({'telethon': stub, 'telethon.types': fake_types, 'telethon.sessions': sessions})

with tempfile.TemporaryDirectory() as folder:
    os.environ.update({
        'DATA_DIR':folder, 'TG_BOT_TOKEN':'TEST-DO-NOT-SEND', 'TG_OWNER_ID':'12345',
        'TG_PUBLIC_CHANNEL':'@na_ladoni_space', 'TG_CHANNEL':'@na_ladoni_space',
        'TG_API_ID':'123', 'TG_API_HASH':'fake', 'VK_STORY_ENABLED':'1',
        'VK_CHANNEL_ENABLED':'1', 'MAX_TOKEN':'test', 'MAX_CHAT_ID':'-777',
    })
    sys.path.insert(0, str(ROOT))
    spec=importlib.util.spec_from_file_location('protected_main_test', ROOT/'tg_to_both.py')
    mod=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.PROTECTED_MODE
    assert mod.DATA_DIR==Path(folder)/'protected_pipeline'
    assert mod.LOCAL_SESSION==str(Path(folder)/'telegram_account')
    mod.protected_check_source(987,12345)
    assert json.loads((mod.DATA_DIR/'protected_source.json').read_text()) == {'bot_id':987,'owner_id':12345}
    try:
        mod.protected_check_source(1000,12345)
        raise AssertionError('Source changing with existing progress must fail')
    except RuntimeError:
        pass
    msg=lambda text, out: types.SimpleNamespace(raw_text=text,out=out,media=None)
    assert mod.skipped_batch_reason([msg('/start',True)])=='команда боту'
    assert mod.skipped_batch_reason([msg('service',False)])=='входящее сообщение бота'
    assert mod.skipped_batch_reason([msg('Обычный пост',True)]) is None

    mod.protected_bot_identity=lambda:(987,'@new_protected_bot')
    calls=[]
    class FakeClient:
        def __init__(self,*args,**kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self,*args): pass
        async def get_me(self): return types.SimpleNamespace(id=12345,bot=False)
        async def get_entity(self, name):
            calls.append(('entity',name))
            return types.SimpleNamespace(id=987,bot=True)
        async def get_messages(self,src,limit):
            calls.append(('get_messages',src.id,limit))
            return [types.SimpleNamespace(id=90)]
    class FakeVK: pass
    class FakeMAX:
        def __init__(self,*args): self.chat_id=-777
    async def fake_process_scan(tg,source,vk,max_client,vk_last,max_last,channel_last,story_last):
        calls.append(('scan',source.id,vk_last,max_last,channel_last,story_last))
        return vk_last,max_last,channel_last,story_last
    mod.TelegramClient=FakeClient
    mod.VK=FakeVK
    mod.MaxClient=FakeMAX
    mod.process_scan=fake_process_scan
    asyncio.run(mod.autopost(once=True))
    assert ('entity','@new_protected_bot') in calls
    assert ('scan',987,90,90,90,90) in calls,calls
    assert mod.checkpoint_load()==90
    assert mod.read_max_last_id()==90
    assert mod.read_channel_last_id()==90
    assert mod.story_checkpoint_load()==90
    # No old channel checkpoint is read or overwritten.
    assert not (Path(folder)/'last_vk_id.json').exists()
    print('PASS: bot source resolved automatically; own account validated; state isolated')
    print('PASS: /start and bot replies skipped; all 4 checkpoints initialized without legacy state')
