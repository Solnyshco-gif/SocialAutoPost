"""Local FFmpeg integration and offline API regression tests."""
import asyncio
import importlib.util
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import video_media

class LocalVideoTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'ffmpeg required')
    def test_real_video_remux_and_transcode(self):
        with tempfile.TemporaryDirectory() as tmp:
            for ext, codec in [('mp4', 'libx264'), ('webm', 'libvpx-vp9')]:
                path = Path(tmp) / ('clip.' + ext)
                subprocess.run(['ffmpeg','-nostdin','-v','error','-y','-f','lavfi','-i','color=c=blue:s=160x96:r=10:d=1','-c:v',codec,'-threads','1','-pix_fmt','yuv420p',str(path)],check=True)
                original = path.read_bytes()
                output = video_media.prepare(path)
                video, audio, duration = video_media.probe(output)
                self.assertEqual(video['codec_name'], 'h264')
                self.assertEqual(video['pix_fmt'], 'yuv420p')
                self.assertAlmostEqual(duration, 1, places=1)
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(video_media.upload_path(path), output)
                self.assertLess(output.read_bytes().find(b'moov'), output.read_bytes().find(b'mdat'))
    @unittest.skipUnless(shutil.which('ffprobe'), 'ffprobe required')
    def test_corrupt_file_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'bad.mp4'; path.write_bytes(b'not a video')
            with self.assertRaises(video_media.VideoValidationError): video_media.prepare(path)
            self.assertFalse(video_media.sidecar(path).exists())

class APITest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); self.root = Path(tmp.name)
        with patch.dict(os.environ, {'DATA_DIR':tmp.name,'TG_BOT_TOKEN':'','VK_VIDEO_REQUIRE_SUBSCRIBERS':'1'}):
            spec = importlib.util.spec_from_file_location('v27_api_test', Path(__file__).with_name('tg_to_both.py'))
            self.m = importlib.util.module_from_spec(spec); spec.loader.exec_module(self.m)
        self.m.save_max_last_id(10)
        self.video = self.root/'clip.mp4'; self.video.write_bytes(b'test data')
        self.msg = SimpleNamespace(id=11,raw_text='test',entities=[],media=True)
    def test_vk_ready_only_with_matching_processed_video(self):
        m = self.m; vk = object.__new__(m.VK)
        v = {'id':88,'owner_id':-m.VK_GROUP_ID,'duration':5,'player':'https://example.test/player','first_frame':[{'url':'https://example.test/frame'}]}
        for item in ({**v,'processing':1},{**v,'converting':1},{**v,'duration':0},{**v,'first_frame':[]},{**v,'id':89},{**v,'error_code':1}):
            vk.method = Mock(return_value={'items':[item]})
            with self.assertRaises(m.VKVideoNotReady): vk.ensure_video_ready(f'video-{m.VK_GROUP_ID}_88')
        vk.method = Mock(return_value={'items':[v]})
        vk.ensure_video_ready(f'video-{m.VK_GROUP_ID}_88')
    def test_vk_no_wall_until_ready_and_no_reupload(self):
        m = self.m
        vk = SimpleNamespace(upload_video=Mock(return_value=f'video-{m.VK_GROUP_ID}_88'),ensure_video_members=Mock(return_value=f'video-{m.VK_GROUP_ID}_88'),ensure_video_ready=Mock(side_effect=[m.VKVideoNotReady('pending'),None]),post=Mock(return_value=4),comment=Mock())
        with patch.object(m,'media_messages',return_value=[self.msg]), patch.object(m,'media_type',return_value='video'), patch.object(m,'is_photo',return_value=False), patch.object(m,'telegram_text',return_value='test'):
            with self.assertRaises(m.VKVideoNotReady): asyncio.run(m.publish_vk(vk,[self.msg],{11:self.video},10))
            vk.post.assert_not_called()
            asyncio.run(m.publish_vk(vk,[self.msg],{11:self.video},10))
        self.assertEqual(vk.upload_video.call_count,1)
        self.assertEqual(vk.post.call_count,1)
    def test_max_not_ready_no_retries_inside_send(self):
        m = self.m; client = object.__new__(m.MaxClient); client.chat_id=1
        client.http=SimpleNamespace(post=Mock(return_value=SimpleNamespace(status_code=400,json=lambda:{'code':'attachment.not.ready'})))
        with self.assertRaises(m.MaxNotReady): client.send('test',[{'type':'video','payload':{'token':'x'}}])
        self.assertEqual(client.http.post.call_count,1)
    def test_max_reuses_saved_token(self):
        m=self.m; client=SimpleNamespace(chat_id=1,upload=Mock(return_value={'type':'video','payload':{'token':'test'}}),send=Mock(side_effect=[m.MaxNotReady('pending'),None]))
        with patch.object(m,'media_messages',return_value=[self.msg]),patch.object(m,'media_type',return_value='video'),patch.object(m,'telegram_html',return_value='test'),patch.object(m.asyncio,'sleep',new=__import__('unittest').mock.AsyncMock()):
            with self.assertRaises(m.MaxNotReady): asyncio.run(m.publish_max(client,[self.msg],{11:self.video}))
            self.assertFalse(m.max_state_read().get('pending'))
            self.assertTrue(m.MAX_MEDIA_CACHE.exists())
            asyncio.run(m.publish_max(client,[self.msg],{11:self.video}))
        self.assertEqual(client.upload.call_count,1)
        self.assertEqual(m.read_max_last_id(),11)
        self.assertFalse(m.MAX_MEDIA_CACHE.exists())
