#!/usr/bin/env python3
"""Local safe test for photo story V13; no VK tokens or web access needed."""
from pathlib import Path
from tempfile import TemporaryDirectory
from PIL import Image, ImageDraw
import json
from unittest.mock import patch
import vk_story_mobile_style as story


def sample(i):
    colors = [(63,110,170),(194,116,58),(86,151,121),(111,76,151),(153,130,83)]
    pic = Image.new('RGB', (1200,850), colors[i%len(colors)])
    d=ImageDraw.Draw(pic)
    for j in range(8):
        d.ellipse((i*17+j*123, j*46, i*17+j*123+170, j*46+170),
                  fill=(25+(i*31+j*7)%220, 28+(i*29+j*12)%220, 35+(i*42+j*4)%220))
    return pic


class FakeVK:
    def __init__(self):
        self.methods=[]
        self.http=self
        self.upload = 'good'
    def method(self, name, **kwargs):
        self.methods.append((name,kwargs))
        if name=='wall.getById':
            return [{'owner_id':-242330237,'id':98,'text':'Тест историй ВК — пять изображений',
                     'attachments':[{'type':'photo','photo':{'sizes':[{'url':f'https://example.org/image{j}.jpg','width':500,'height':600}]}} for j in range(7)]}]
        if name == 'stories.getPhotoUploadServer':
            stickers = json.loads(kwargs['clickable_stickers'])
            polygon=stickers['clickable_stickers'][0]['clickable_area']
            assert len(polygon)==4 and polygon[0]['x']>=0 and polygon[0]['y']>=0
            return {'upload_url':'https://example.org/upload'}
        if name=='stories.save':
            return [{'id':150,'owner_id':-242330237}]
        raise AssertionError(name)
    def post(self, url, files=None, **kwargs):
        assert url=='https://example.org/upload'
        assert files and 'file' in files
        return FakeResponse(self.upload)

class FakeResponse:
    def __init__(self,kind):self.kind=kind
    def raise_for_status(self):pass
    def json(self):
        return {'response':{'upload_result':'dummy-upload-result'}} if self.kind=='good' else {'response':{}}


def main():
    with TemporaryDirectory() as d:
        photos=[sample(i) for i in range(5)]
        try:
            bounds=[]
            for n in range(1,6):
                path=Path(d)/f'story_{n}.jpg'
                box=story.make_story(photos[:n], 'Большой телескоп строили много лет и сделали открытие',path,layout_key=97+n)
                assert path.exists() and path.stat().st_size>5000
                with Image.open(path) as pic:
                    assert pic.size==(story.W,story.H)
                assert all(isinstance(x,int) for x in box)
                assert 0 < box[0]<box[2]<=story.W and 0<=box[1]<box[3]<=story.H
                assert box[0] == (story.W-(box[2]-box[0]))//2
                assert box[1] == (story.H-(box[3]-box[1]))//2
                bounds.append(box)
            assert len(set(bounds))>=4, bounds
            assert len(story.collage_rects(5,840,550))==5
            print('Рендер: 1–5 фото ОК; каждая карточка строго по центру')
        finally:
            for p in photos:p.close()
        vk=FakeVK()
        before=[]
        with patch.object(story,'fetch_photo',side_effect=lambda v,url:sample(int(url.split('image')[1].split('.')[0]))):
            got=story.publish_wall_story(vk,242330237,98,before_save=lambda:before.append('pending'))
            assert got[0]['id']==150
            assert before==['pending']
            assert [method for method,_ in vk.methods]==['wall.getById','stories.getPhotoUploadServer','stories.save']
            assert len(story.photo_urls(vk.method('wall.getById')[0]))==5
            assert sum(method=='stories.save' for method,_ in vk.methods)==1
            print('Публикация: 5 фото, sticker, pending до save ОК')
        vk=FakeVK()
        vk.upload='empty'
        with patch.object(story,'fetch_photo',side_effect=lambda v,url:sample(0)):
            try:
                story.publish_wall_story(vk,242330237,98,before_save=lambda:before.append('bad'))
                raise AssertionError('expected failure')
            except story.StoryPublishError as exc:
                assert 'upload_result' in str(exc)
                assert not any(m=='stories.save' for m,_ in vk.methods)
                assert before==['pending']
                print('Пустой upload_result: безопасная ошибка, stories.save не вызван')
    print('Все локальные тесты прошли')

if __name__=='__main__':main()
