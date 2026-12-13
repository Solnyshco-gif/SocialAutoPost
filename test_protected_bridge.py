import tempfile
import unittest
from pathlib import Path
from tg_protected_bridge import connect_db, enqueue_updates, saved_offset, publish_pending, next_ready_batch

class FakeAPI:
    def __init__(self):
        self.calls=[]
    def call(self, method, params, timeout=30):
        self.calls.append((method, params))
        if method == 'copyMessage': return {'message_id': 1234}
        if method == 'copyMessages': return [{'message_id': i+1} for i in range(len(params['message_ids']))]
        raise AssertionError(method)

class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect_db(Path(self.temp.name)/'test.sqlite')
        self.api = FakeAPI()
    def tearDown(self):
        self.db.close()
        self.temp.cleanup()
    def update(self, uid, mid, owner=101, media=''):
        msg = {'from': {'id': owner}, 'chat': {'id': owner, 'type': 'private'}, 'message_id': mid,
               'text': 'hello'}
        if media:
            msg.pop('text'); msg['media_group_id']=media; msg['video']={'file_id':'x'}
        return {'update_id': uid, 'message': msg}
    def test_single(self):
        enqueue_updates(self.db, [self.update(100, 5)], 101)
        self.assertEqual(saved_offset(self.db),101)
        self.assertEqual(publish_pending(self.db, self.api, 101, '@public'),1)
        self.assertEqual(self.api.calls[0][0], 'copyMessage')
        self.assertEqual(self.api.calls[0][1]['protect_content'], True)
        self.assertEqual(publish_pending(self.db, self.api, 101, '@public'),0)
    def test_album(self):
        enqueue_updates(self.db,[self.update(101,7,media='g'),self.update(102,8,media='g')],101)
        self.assertIsNone(next_ready_batch(self.db))
        self.db.execute('UPDATE pending SET received=0'); self.db.commit()
        self.assertEqual(publish_pending(self.db,self.api,101,'@public'),2)
        self.assertEqual(self.api.calls[0][0], 'copyMessages')
        self.assertEqual(self.api.calls[0][1]['message_ids'],[7,8])
    def test_single_video_and_mixed_album(self):
        video = self.update(110, 30)
        video['message'].pop('text')
        video['message']['video'] = {'file_id': 'video-id'}
        video['message']['caption'] = 'Video caption'
        enqueue_updates(self.db, [video], 101)
        self.assertEqual(publish_pending(self.db, self.api, 101, '@public'), 1)
        self.assertEqual(self.api.calls[-1][0], 'copyMessage')
        photo = self.update(111, 31, media='mixed')
        photo['message'].pop('video')
        photo['message']['photo'] = [{'file_id': 'photo-id', 'width': 500, 'height': 500}]
        second = self.update(112, 32, media='mixed')
        enqueue_updates(self.db, [photo, second], 101)
        self.db.execute('UPDATE pending SET received=0'); self.db.commit()
        self.assertEqual(publish_pending(self.db, self.api, 101, '@public'), 2)
        self.assertEqual(self.api.calls[-1][0], 'copyMessages')
        self.assertEqual(self.api.calls[-1][1]['message_ids'], [31, 32])
        self.assertTrue(self.api.calls[-1][1]['protect_content'])
    def test_other_sender(self):
        enqueue_updates(self.db,[self.update(105,2,owner=202)],101)
        self.assertEqual(saved_offset(self.db),106)
        self.assertEqual(publish_pending(self.db,self.api,101,'@public'),0)
    def test_queue_persists(self):
        enqueue_updates(self.db,[self.update(101,2,media='g')],101)
        self.db.close()
        self.db=connect_db(Path(self.temp.name)/'test.sqlite')
        self.assertEqual(saved_offset(self.db),102)
        self.db.execute('UPDATE pending SET received=0'); self.db.commit()
        self.assertEqual(publish_pending(self.db,self.api,101,'@public'),1)

if __name__=='__main__': unittest.main()
