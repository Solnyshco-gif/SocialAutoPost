#!/usr/bin/env python3
"""No-network checks: VK story reads original Telegram photos, not VK CDN."""
from pathlib import Path
from tempfile import TemporaryDirectory
from PIL import Image
import json
from unittest.mock import patch
import vk_story_mobile_style as story


class FakeResponse:
    def raise_for_status(self):
        pass
    def json(self):
        return {'response': {'upload_result': 'test-result'}}


class FakeVK:
    def __init__(self):
        self.http = self
        self.calls=[]
    def method(self, name, **params):
        self.calls.append(name)
        if name == 'stories.getPhotoUploadServer':
            stickers=json.loads(params['clickable_stickers'])
            assert stickers['clickable_stickers'][0]['post_id']==104
            return {'upload_url': 'https://example.org/upload'}
        if name == 'stories.save':
            return [{'id': 700}]
        raise AssertionError('Unexpected wall.getById or API call: '+name)
    def post(self, url, files=None, **kwargs):
        assert url == 'https://example.org/upload'
        assert files and 'file' in files
        return FakeResponse()


def main():
    for count in range(1, 6):
        with TemporaryDirectory() as tmp:
            local=[]
            for i in range(count):
                filename=Path(tmp)/f'telegram-{i}.jpg'
                Image.new('RGB',(1280,850),(80+i*25,120,200)).save(filename)
                local.append(filename)
            vk=FakeVK()
            pending=[]
            with patch.object(story, 'get_post', side_effect=AssertionError('wall.getById forbidden')),\
                 patch.object(story, 'fetch_photo', side_effect=AssertionError('VK CDN forbidden')):
                result=story.publish_wall_story(vk,242330237,104,
                    before_save=lambda: pending.append(True),
                    source_paths=local, source_text='Телескоп: как строят большое зеркало')
            assert result[0]['id']==700
            assert pending==[True]
            assert vk.calls==['stories.getPhotoUploadServer','stories.save'], vk.calls
    print('V15 OK: 1–5 локальных фото Telegram, без wall.getById/CDN, pending до save')


if __name__=='__main__': main()
