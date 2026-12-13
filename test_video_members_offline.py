"""Mock VK responses; exercise strict privacy, no network."""
import os, sys, tempfile, types, unittest
from pathlib import Path
from unittest.mock import patch
try:
    import telethon
except ImportError:
    stub=types.ModuleType('telethon'); stub.TelegramClient=object; stub.types=types.SimpleNamespace()
    session=types.ModuleType('telethon.sessions'); session.StringSession=object
    sys.modules['telethon']=stub; sys.modules['telethon.sessions']=session
with tempfile.TemporaryDirectory() as state:
    os.environ['DATA_DIR']=state; os.environ['VK_VIDEO_REQUIRE_SUBSCRIBERS']='1'; os.environ.pop('TG_BOT_TOKEN',None)
    import tg_to_both as mod
    class Test(unittest.TestCase):
        def setUp(self):
            self.strict_patch=patch.object(mod,'VK_VIDEO_REQUIRE_SUBSCRIBERS',True); self.strict_patch.start(); self.addCleanup(self.strict_patch.stop)
            self.tmp=tempfile.TemporaryDirectory(); self.path=Path(self.tmp.name)/'sample.mp4'; self.path.write_bytes(b'fake-video')
            self.vk=object.__new__(mod.VK); self.calls=[]; self.view='all'; self.comment='all'; self.accept=True; self.after_upload_view=None
            self.vk.method=self.method
        def tearDown(self): self.tmp.cleanup()
        def method(self,method_name,**kw):
            self.calls.append((method_name,kw))
            if method_name=='video.save':
                self.assertEqual((kw['privacy_view'],kw['privacy_comment']),('members','members'))
                return {'owner_id':-mod.VK_GROUP_ID,'video_id':88,'upload_url':'https://upload.vk.com/video','access_key':'fakeKey'}
            self.assertEqual(kw['_query'],{'v':'5.291','client_id':'6287487','vk_platform':'web2'})
            self.assertEqual(kw['owner_id'],-mod.VK_GROUP_ID); self.assertEqual(kw['video_id'],88)
            if method_name=='video.getVideoForEdit':
                return {'groups': [{'id': mod.VK_GROUP_ID}], 'item': {
                    'privacy_view': {'category': self.view, 'lists': {'allowed': [], 'excluded': []}},
                    'privacy_comment': {'category': self.comment, 'lists': {'allowed': [], 'excluded': []}}}}
            if method_name=='video.edit':
                self.assertEqual((kw['privacy_view'],kw['privacy_comment']),('members','members'))
                self.assertEqual(kw['name'],'title'); self.assertEqual(kw['desc'],'description')
                if self.accept: self.view=self.comment='members'
                return {'success':1,'access_key':'fakeKey'}
            raise AssertionError(method_name)
        def upload(self,*args,**kwargs):
            self.assertEqual((self.view,self.comment),('members','members'))
            if self.after_upload_view is not None:
                self.view=self.after_upload_view; self.accept=False
            return types.SimpleNamespace(status_code=200,raise_for_status=lambda:None,json=lambda:{'video_id':88,'size':10,'access_key':'fakeKey'})
        def test_verified(self):
            with patch.object(mod.requests,'post',side_effect=self.upload) as post:
                self.assertEqual(self.vk.upload_video(self.path,'title','description',message_id=1),f'video-{mod.VK_GROUP_ID}_88')
                self.assertEqual(post.call_count,1)
                self.assertEqual(self.vk.upload_video(self.path,'title','description',message_id=1),f'video-{mod.VK_GROUP_ID}_88')
                self.assertEqual(post.call_count,1)
            self.assertEqual(sum(name=='video.save' for name,_ in self.calls),1)
            self.assertEqual(mod.video_pending_read(mod.video_pending_path(1))['stage'],'uploaded')
        def test_denial_never_uploads_or_reallocates(self):
            self.accept=False
            with patch.object(mod.requests,'post') as post:
                for _ in range(2):
                    with self.assertRaisesRegex(RuntimeError,'не подтверждён'):
                        self.vk.upload_video(self.path,'title','description',message_id=2)
                post.assert_not_called()
            self.assertEqual(sum(name=='video.save' for name,_ in self.calls),1)
        def test_no_public_alias(self):
            for response in ({'privacy_view':'all','privacy_comment':'all'},{'privacy_view':'members'}, {'privacy_view':'members','privacy_comment':'all'},{'privacy':{'view':[{'alias':'all'},{'alias':'members'}],'comment':[{'alias':'members'}]}}, {'privacy_view':'members','privacy_comment':'members','video':{'privacy_view':'all','privacy_comment':'members'}}):
                self.assertFalse(mod.video_members_confirmed(response))
            self.assertTrue(mod.video_members_confirmed({'privacy_view':['members'],'privacy_comment':{'alias':'members'}}))
        def test_actual_shape_and_exceptions(self):
            def value(category='members', allowed=None, excluded=None):
                return {'category': category, 'lists': {'allowed': allowed or [], 'excluded': excluded or []}}
            def data(view, comment):
                return {'groups': [{'id': mod.VK_GROUP_ID}], 'item': {'privacy_view': view, 'privacy_comment': comment}}
            self.assertTrue(mod.video_members_confirmed(data(value(), value())))
            for view, comment in [(value('all'), value()), (value(), value('all')), (value(allowed=[123]), value()),
                                  (value(), value(excluded=[123])), ({'category':'members','alias':'all'}, value()),
                                  ({'category':'members','lists':None}, value()), (value(), None)]:
                self.assertFalse(mod.video_members_confirmed(data(view, comment)))
        def test_post_upload_privacy_failure_no_reupload(self):
            self.after_upload_view='all'
            with patch.object(mod.requests,'post',side_effect=self.upload) as post:
                with self.assertRaises(mod.VKVideoPrivacyError):
                    self.vk.upload_video(self.path,'title','description',message_id=3)
                self.assertEqual(mod.video_pending_read(mod.video_pending_path(3))['stage'],'uploaded')
                self.accept=True; self.after_upload_view=None
                self.assertEqual(self.vk.upload_video(self.path,'title','description',message_id=3),f'video-{mod.VK_GROUP_ID}_88')
                self.assertEqual(post.call_count,1)
        def test_wire_query(self):
            vk=object.__new__(mod.VK); vk.user_token=lambda:'fake-token'
            response=types.SimpleNamespace(status_code=200,raise_for_status=lambda:None,json=lambda:{'response':{'success':1}})
            with patch.object(mod.requests.Session,'post',return_value=response) as post:
                vk.http=mod.requests.Session()
                vk.method('video.edit',_query=mod.VK_VIDEO_WEB_QUERY,privacy_view='members',privacy_comment='members',name='title')
                args,kwargs=post.call_args
                self.assertEqual(args[0],'https://api.vk.com/method/video.edit')
                self.assertEqual(kwargs['params'],mod.VK_VIDEO_WEB_QUERY)
                self.assertEqual(kwargs['data'],{'access_token':'fake-token','privacy_view':'members','privacy_comment':'members','name':'title'})
                self.assertFalse(kwargs['allow_redirects'])
        def test_cached_no_link_key(self):
            self.view=self.comment='members'
            self.assertEqual(self.vk.ensure_video_members(f'video-{mod.VK_GROUP_ID}_88_fakeKey','title','description'),f'video-{mod.VK_GROUP_ID}_88')
    if __name__=='__main__': unittest.main()
