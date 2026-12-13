#!/usr/bin/env python3
"""Offline cache/resume test. No tokens/network. Tests real functions from tg_to_both.py."""
import ast
import asyncio
import hashlib
import json
import logging
from pathlib import Path
import re
import tempfile
import time
from types import SimpleNamespace

source = Path(__file__).with_name('tg_to_both.py').read_text(encoding='utf-8')
parsed = ast.parse(source)
selected = ['_saved_photo_cache_key','_saved_photo_cache_read', '_saved_photo_cache_write',
            '_saved_photo_digest', 'saved_photo_get', 'saved_photo_put',
            'saved_photo_forget_batch', 'publish_vk']
nodes = [node for node in parsed.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
         and node.name in selected]
assert len(nodes) == len(selected)

with tempfile.TemporaryDirectory() as temp:
    namespace = dict(Path=Path, VK=type('VK',(),{}), json=json, re=re, time=time, hashlib=hashlib,
                     asyncio=asyncio, LOG=logging.getLogger('test'), SOURCE='@na_ladoni_space',
                     VK_GROUP_ID=242330237, VK_SAVED_PHOTO_CACHE=Path(temp)/'vk_saved_photo_cache.json',
                     telegram_text=lambda m:'Проверка' if m.raw_text else '',
                     media_messages=lambda batch:batch,
                     is_photo=lambda _:True, COMMENT_ON_POST=False)
    events=[]
    namespace['checkpoint_save'] = lambda *args, **kwargs: events.append(('checkpoint',args))
    namespace['wall_post_links_save'] = lambda *args, **kwargs: events.append(('wall',args))
    exec(compile(ast.Module(body=nodes,type_ignores=[]), 'tg_to_both_extracted', 'exec'), namespace)

    paths={}
    batch=[]
    for i in range(3):
        ident=201+i
        path=Path(temp)/f'photo{i}.jpg'
        path.write_bytes(b'\xff\xd8\xff' + bytes([i])*150)
        paths[ident]=path
        batch.append(SimpleNamespace(id=ident, raw_text=('Caption' if i==0 else ''),media=True))
    class FakeVK:
        def __init__(self):
            self.attempts=[]
            self.fail_once=True
            self.posts=0
        def upload_photo(self,path):
            idx=int(path.stem[-1]);self.attempts.append(idx)
            if idx==2 and self.fail_once:
                self.fail_once=False
                raise RuntimeError('VK returned empty photo')
            return 'photo-242330237_' + str(300+idx)
        def post(self,text,attachments,guid):
            self.posts+=1
            assert len(attachments)==3
            return 98
    vk=FakeVK()
    try:
        asyncio.run(namespace['publish_vk'](vk,batch,paths,200))
        raise AssertionError('Expected transient error')
    except RuntimeError as exc:
        assert 'empty photo' in str(exc)
    assert vk.attempts==[0,1,2],vk.attempts
    assert len(namespace['_saved_photo_cache_read']())==2
    assert not vk.posts

    # Resume in second invocation, no repeated upload for first two photos.
    asyncio.run(namespace['publish_vk'](vk,batch,paths,200))
    assert vk.attempts==[0,1,2,2],vk.attempts
    assert vk.posts==1
    assert len(namespace['_saved_photo_cache_read']())==0
    assert len(events)==2

    # Changed source cannot use stale cache.
    namespace['saved_photo_put'](201,paths[201],'photo-242330237_987')
    assert namespace['saved_photo_get'](201,paths[201])=='photo-242330237_987'
    paths[201].write_bytes(b'different file')
    assert namespace['saved_photo_get'](201,paths[201]) is None
    print('V14 OK: cache survives retry, avoids duplicate uploads, clears after wall.post, checks SHA-256')
