"""Offline regression of real Pillow rendering, Telegram bridge and album uploads."""
import asyncio
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
from pathlib import Path
from email.parser import BytesParser
from email.policy import default
from PIL import Image, ImageChops, ImageDraw
import image_branding as brand
from tg_protected_bridge import BotAPI, connect_db, enqueue_updates, publish_pending, saved_offset

class FakeAPI:
    def __init__(self, source): self.source=source; self.calls=[]; self.downloads=[]
    def download(self, fid, path): self.downloads.append(fid); path.write_bytes(self.source.read_bytes())
    def call(self, method, params, timeout=30, uploads=None):
        self.calls.append((method, params, list(uploads or {})))
        for path in (uploads or {}).values():
            with Image.open(path) as im: assert im.format=='JPEG' and im.size==(800,500)
        if method=='sendPhoto': return {'message_id': 123}
        if method=='sendMediaGroup': return [{'message_id':123+i} for i in range(len(params['media']))]
        if method=='copyMessage': return {'message_id':124}
        if method=='copyMessages': return [{'message_id':124+i} for i in range(len(params['message_ids']))]
        raise AssertionError(method)

@patch.dict(os.environ, {"IMAGE_LOGO_ENABLED": "1"})
class BrandTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)
        self.src=self.root/'source.png'; Image.new('RGB',(800,500),(10,20,30)).save(self.src)
        # Use a generated test fixture instead of depending on private channel artwork.
        self.logo=self.root/'test_logo.png'
        stamp=Image.new('RGBA',(100,100),(0,0,0,0))
        ImageDraw.Draw(stamp).ellipse((10,10,90,90),fill=(255,255,255,255))
        stamp.save(self.logo)
        self.previous_logo=brand.LOGO
        brand.LOGO=self.logo
        brand._logo.cache_clear()
    def tearDown(self):
        brand.LOGO=self.previous_logo
        brand._logo.cache_clear()
        self.tmp.cleanup()
    def test_formats_and_placement(self):
        for fmt in ('JPEG','PNG','WEBP','BMP','TIFF','GIF','AVIF'):
            for size in ((900,500),(500,900),(600,600)):
                original=self.root/'input.bin'; target=self.root/'output.jpg'
                Image.new('RGB',size,(8,8,8)).save(original,format=fmt)
                before=original.read_bytes(); brand.brand_image(original,target)
                with Image.open(target) as im:
                    self.assertEqual(im.size,size)
                    self.assertEqual(im.format,'JPEG')
                    # Visible bright logo should fit in the upper-left proportionate box.
                    box=im.convert('L').point(lambda x:255 if x>100 else 0).getbbox()
                    self.assertIsNotNone(box)
                    self.assertLessEqual(box[2], round(min(size)*.24)+4)
                    self.assertLessEqual(box[3], round(min(size)*.24)+4)
                    self.assertGreaterEqual(box[0], round(min(size)*.04)-3)
                self.assertEqual(original.read_bytes(),before)
                second=self.root/'again.jpg'; brand.brand_image(original,second)
                self.assertEqual(target.read_bytes(),second.read_bytes())
    def test_exif_alpha_and_resize(self):
        p=self.root/'rotated.jpg'; exif=Image.Exif(); exif[274]=6
        Image.new('RGB',(900,500),'black').save(p,exif=exif)
        out=self.root/'output.jpg'; brand.brand_image(p,out)
        with Image.open(out) as im: self.assertEqual(im.size,(500,900)); self.assertIsNone(im.getexif().get(274))
        p=self.root/'transparent.png'; Image.new('RGBA',(2500,1000),(255,0,0,0)).save(p)
        brand.brand_image(p,out)
        with Image.open(out) as im: self.assertEqual(im.size,(1920,768)); self.assertLess(max(im.getpixel((1800,700))),25)
    def test_bridge_single_album_and_migration(self):
        dbpath=self.root/'queue.sqlite'
        old=sqlite3.connect(dbpath); old.execute('CREATE TABLE pending (update_id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL, media_group_id TEXT NOT NULL, received REAL NOT NULL)'); old.commit(); old.close()
        db=connect_db(dbpath); api=FakeAPI(self.src)
        def update(uid, mid, group='',doc=False):
            message={'from':{'id':101},'chat':{'id':101,'type':'private'},'message_id':mid,'caption':'Космос','caption_entities':[{'type':'bold','offset':0,'length':6}]}
            if doc: message['document']={'file_id':'doc','mime_type':'image/webp','file_name':'space.webp'}
            else: message['photo']=[{'file_id':'small','width':100,'height':50},{'file_id':'large','width':800,'height':500}]
            if group: message['media_group_id']=group
            return {'update_id':uid,'message':message}
        enqueue_updates(db,[update(10,20)],101)
        self.assertEqual(publish_pending(db,api,101,'@public'),1)
        self.assertEqual(api.calls[0][0],'sendPhoto'); self.assertEqual(api.downloads,['large']); self.assertTrue(api.calls[0][1]['protect_content']); self.assertEqual(api.calls[0][1]['caption_entities'][0]['length'],6)
        enqueue_updates(db,[update(11,21,'g'),update(12,22,'g',True)],101)
        db.close(); db=connect_db(dbpath); self.assertEqual(saved_offset(db),13)
        db.execute('UPDATE pending SET received=0'); db.commit()
        self.assertEqual(publish_pending(db,api,101,'@public'),2)
        method, fields, files=api.calls[-1]; self.assertEqual(method,'sendMediaGroup'); self.assertTrue(fields['protect_content']); self.assertEqual(files,['file0','file1']); self.assertEqual(api.downloads,['large','large','doc']); self.assertEqual(len(fields['media']),2)
        self.assertEqual(publish_pending(db,api,101,'@public'),0); db.close()
    def test_multipart(self):
        api=BotAPI('FAKE')
        class HTTP:
            def post(self,url,data,headers,timeout):
                message=BytesParser(policy=default).parsebytes(b'Content-Type: '+headers['Content-Type'].encode()+b'\r\nMIME-Version: 1.0\r\n\r\n'+data.read())
                parts={p.get_param('name',header='content-disposition'):p.get_payload(decode=True) for p in message.iter_parts()}
                assert parts['protect_content']==b'true'
                assert parts['caption'].decode()=='Космос'
                assert parts['photo'].startswith(b'\xff\xd8\xff')
                return types.SimpleNamespace(json=lambda:{'ok':True,'result':{'message_id':1}})
        api._http=HTTP(); path=self.root/'photo.jpg'; brand.brand_image(self.src,path)
        self.assertEqual(api.call('sendPhoto',{'protect_content':True,'caption':'Космос'},uploads={'photo':path}),{'message_id':1})

if __name__=='__main__': unittest.main()
