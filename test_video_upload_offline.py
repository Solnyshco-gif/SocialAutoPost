"""Exercise actual VK/MAX upload code, local multipart wire format, no network."""
import os, sys, tempfile, types, unittest
from pathlib import Path
from unittest.mock import patch
from email.parser import BytesParser
from email.policy import default
import requests

if 'telethon' not in sys.modules:
    try:
        import telethon
    except ImportError:
        stub=types.ModuleType('telethon'); stub.TelegramClient=object
        stub.types=types.SimpleNamespace()
        session=types.ModuleType('telethon.sessions'); session.StringSession=object
        sys.modules['telethon']=stub; sys.modules['telethon.sessions']=session

with tempfile.TemporaryDirectory() as state:
    os.environ['DATA_DIR']=state
    os.environ['VK_VIDEO_REQUIRE_SUBSCRIBERS']='0'
    os.environ.pop('TG_BOT_TOKEN',None)
    import tg_to_both as mod

    class UploadTest(unittest.TestCase):
        def setUp(self):
            self.tmp=tempfile.TemporaryDirectory(); self.path=Path(self.tmp.name)/'sample.mp4'
            self.payload=b'video-test'*100_000; self.path.write_bytes(self.payload)
        def tearDown(self): self.tmp.cleanup()
        def check_body(self, body, field):
            chunks=list(body)
            self.assertLessEqual(max(map(len,chunks)),256*1024)
            self.assertEqual(sum(map(len,chunks)),len(body))
            prepared=requests.Request('POST','https://example.org', data=body,
                headers={'Content-Type':body.content_type}).prepare()
            self.assertEqual(int(prepared.headers['Content-Length']),len(body))
            self.assertNotIn('Transfer-Encoding',prepared.headers)
            message=BytesParser(policy=default).parsebytes(b'Content-Type: '+body.content_type.encode()+b'\r\nMIME-Version: 1.0\r\n\r\n'+b''.join(chunks))
            part=list(message.iter_parts())[0]
            self.assertEqual(part.get_param('name',header='content-disposition'),field)
            self.assertEqual(part.get_payload(decode=True), self.payload)
        def test_vk_video(self):
            vk=object.__new__(mod.VK)
            def method(method_name,**kwargs):
                self.assertEqual(method_name,'video.save'); self.assertEqual(kwargs['wallpost'],0)
                self.assertEqual(kwargs['group_id'],mod.VK_GROUP_ID)
                self.assertEqual(kwargs['name'],'title')
                self.assertEqual(kwargs['description'],'Описание\n\n#Космос')
                return {'upload_url':'https://upload.vk.com/video','owner_id':-mod.VK_GROUP_ID,'video_id':88}
            vk.method=method
            def post(url,**kwargs):
                self.check_body(kwargs['data'],'video_file'); self.assertFalse(kwargs['allow_redirects'])
                return types.SimpleNamespace(status_code=200,raise_for_status=lambda:None,json=lambda:{'video_id':88,'size':len(self.payload)})
            with patch.object(mod,'VK_VIDEO_REQUIRE_SUBSCRIBERS',False), patch.object(mod.requests,'post',side_effect=post):
                self.assertEqual(vk.upload_video(self.path,'title','Описание\n\n#Космос'),f'video-{mod.VK_GROUP_ID}_88')
            with patch.object(mod,'VK_VIDEO_REQUIRE_SUBSCRIBERS',False), patch.object(mod.requests,'post',return_value=types.SimpleNamespace(status_code=200,raise_for_status=lambda:None,json=lambda:{'error':'invalid'})):
                with self.assertRaises(RuntimeError): vk.upload_video(self.path,'title','Описание\n\n#Космос')
        def test_video_metadata(self):
            body='2 декабря ESA выпустило ролик.\n\n#Космос #Gaia #Звёзды\nПодписывайся на «КОСМОС НА ЛАДОНИ»'
            self.assertEqual(mod.vk_video_metadata('\nКак звучат 20 000 звёзд?\n\n'+body),('Как звучат 20 000 звёзд?',body))
            self.assertEqual(mod.vk_video_metadata(''),('Космос на ладони',''))
            self.assertEqual(mod.vk_video_metadata('Один абзац'),('Один абзац','Один абзац'))
            title,desc=mod.vk_video_metadata('а'*130+'\n'+'б'*6000)
            self.assertEqual(len(title),100); self.assertEqual(len(desc),5000)
        def test_max_video(self):
            client=object.__new__(mod.MaxClient); client.token='fake'; client.chat_id=123
            client.http=types.SimpleNamespace(verify=True,post=lambda *a,**kw:types.SimpleNamespace(status_code=200,raise_for_status=lambda:None,json=lambda:{'url':'https://fu.oneme.ru/upload','token':'video-token'}))
            def post(url,**kwargs):
                self.check_body(kwargs['data'],'data'); self.assertFalse(kwargs['allow_redirects'])
                return types.SimpleNamespace(status_code=200,json=lambda:{'retval':1})
            with patch.object(mod.requests,'post',side_effect=post):
                self.assertEqual(client.upload(self.path,'video'),{'type':'video','payload':{'token':'video-token'}})
        def test_mixed_post_carousel_disabled(self):
            vk=object.__new__(mod.VK); seen=[]
            vk.method=lambda *a,**kw: seen.append(kw) or {'post_id':99}
            vk.post('mixed',['photo-1_1','video-1_2'],'guid')
            self.assertNotIn('primary_attachments_mode',seen[-1]); self.assertEqual(seen[-1]['attachments'],'photo-1_1,video-1_2')
            vk.post('photos',['photo-1_1','photo-1_2'],'guid2')
            if mod.VK_CAROUSEL: self.assertEqual(seen[-1]['primary_attachments_mode'],'carousel')
    if __name__=='__main__': unittest.main()
