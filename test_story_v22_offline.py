from pathlib import Path
from tempfile import TemporaryDirectory
from PIL import Image
from unittest.mock import patch
import vk_story_mobile_style as story

class Response:
    def __init__(self,status,body):self.status_code=status;self.body=body
    def raise_for_status(self):pass
    def json(self):return self.body

class VK:
    def __init__(self,*responses):self.http=self;self.responses=list(responses);self.calls=[];self.uploads=0
    def method(self,name,**kw):
        self.calls.append((name,kw))
        if name=='stories.getPhotoUploadServer':return {'upload_url':'https://example.org/upload'}
        if name=='stories.save':return [{'id':101}]
        raise AssertionError(name)
    def post(self,url,files,**kw):
        assert kw['allow_redirects'] is False
        self.uploads+=1
        assert files['file'][2]=='image/jpeg'
        return self.responses.pop(0)

with TemporaryDirectory() as d:
    photo=Path(d)/'p.jpg'
    with Image.new('RGB',(800,600),'blue') as im:im.save(photo)
    def publish(vk,pending):return story.publish_wall_story(vk,123,45,source_paths=[photo],source_text='Test',before_save=lambda:pending.append(1))
    ok=Response(200,{'response':{'upload_result':'fake'}})
    denied=Response(200,{'error':{'error_code':1}})
    vk=VK(denied,ok);pending=[]
    assert publish(vk,pending)==[{'id':101}]
    assert pending==[1] and vk.uploads==2
    assert 'clickable_stickers' in vk.calls[0][1]
    assert vk.calls[1][1]['link_text']=='open' and vk.calls[1][1]['link_url']=='https://vk.com/wall-123_45'
    assert 'clickable_stickers' not in vk.calls[1][1]
    assert sum(name=='stories.save' for name,_ in vk.calls)==1
    for responses in [(denied,denied),(Response(500,{}),),(Response(200,{'error':{'error_code':5}}),)]:
        vk=VK(*responses);pending=[]
        try:publish(vk,pending)
        except story.StoryPublishError:pass
        else:raise AssertionError('failure expected')
        assert not pending and vk.uploads==len(responses)
        assert all(name!='stories.save' for name,_ in vk.calls)
    print('PASS: one link fallback on code 1; no fallback on HTTP 500 or auth rejection; no duplicate save')
