"""Offline regression tests for ambiguous delivery and bounded scanning."""
import asyncio
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import requests
import sys
import types
try:
    import telethon
except ImportError:
    if 'telethon' not in sys.modules:
        stub = types.ModuleType('telethon')
        stub.TelegramClient = object
        stub.types = types.SimpleNamespace()
        session = types.ModuleType('telethon.sessions')
        session.StringSession = object
        sys.modules['telethon'] = stub
        sys.modules['telethon.sessions'] = session
import tg_protected_bridge as bridge


class ReliabilityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, {'DATA_DIR': str(self.root), 'TG_BOT_TOKEN': '',
                                      'VK_CHANNEL_ENABLED': '0', 'VK_STORY_ENABLED': '0'})
        with env:
            spec = importlib.util.spec_from_file_location('v25_reliability_test', Path(__file__).with_name('tg_to_both.py'))
            self.m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.m)
        self.m.save_max_last_id(10)
        self.msg = SimpleNamespace(id=11, raw_text='test', media=None, entities=[])

    def test_max_timeout_persists(self):
        class Client:
            def send(self, *args): raise requests.Timeout('secret URL')
        with self.assertRaises(requests.Timeout):
            asyncio.run(self.m.publish_max(Client(), [self.msg], {}))
        self.assertEqual(self.m.max_state_read()['pending']['kind'], 'uncertain')
        self.assertEqual(self.m.read_max_last_id(), 10)
        self.assertFalse(self.m.resolve_max_pending('confirm', 12))
        with self.assertRaises(RuntimeError):
            asyncio.run(self.m.publish_max(Client(), [self.msg], {}))
        self.assertTrue(self.m.resolve_max_pending('confirm', 11))
        self.assertEqual(self.m.read_max_last_id(), 11)
        self.assertFalse(self.m.max_state_read().get('pending'))

    def test_max_rejection_releases_intent(self):
        def reject(*args): raise self.m.MaxRejected('HTTP 429')
        with self.assertRaises(self.m.MaxRejected):
            asyncio.run(self.m.publish_max(SimpleNamespace(send=reject), [self.msg], {}))
        self.assertFalse(self.m.max_state_read().get('pending'))
        self.assertEqual(self.m.read_max_last_id(), 10)

    def test_max_5xx_not_retried(self):
        client = object.__new__(self.m.MaxClient)
        client.chat_id = 1
        client.http = SimpleNamespace(post=unittest.mock.Mock(return_value=SimpleNamespace(status_code=503, json=lambda: {})))
        with self.assertRaises(RuntimeError): client.send('test', [])
        self.assertEqual(client.http.post.call_count, 1)

    def test_max_invalid_can_skip_only_matching_id(self):
        self.m.reserve_max([self.msg], 'invalid')
        self.assertFalse(self.m.resolve_max_pending('skip', 12))
        self.assertTrue(self.m.resolve_max_pending('skip', 11))
        self.assertEqual(self.m.read_max_last_id(), 11)

    def test_bridge_timeout_persists_and_confirm(self):
        db = bridge.connect_db(self.root / 'queue.sqlite')
        self.addCleanup(db.close)
        bridge.enqueue_updates(db, [{'update_id': 1, 'message': {'message_id': 11,
            'chat': {'id': 42, 'type': 'private'}, 'from': {'id': 42}, 'text': 'test'}}], 42)
        api = SimpleNamespace(call=unittest.mock.Mock(side_effect=bridge.BridgeError('network')))
        with self.assertRaises(bridge.BridgeError): bridge.publish_pending(db, api, 42, '@public')
        self.assertEqual(bridge.bridge_pending(db)['ids'], [11])
        self.assertEqual(bridge.publish_pending(db, api, 42, '@public'), 0)
        self.assertEqual(api.call.call_count, 1)
        self.assertFalse(bridge.bridge_resolve('confirm', 12, db))
        self.assertTrue(bridge.bridge_resolve('confirm', 11, db))
        self.assertIsNone(bridge.bridge_pending(db))
        self.assertEqual(bridge.publish_pending(db, api, 42, '@public'), 0)

    def test_stream_keeps_album_together(self):
        consumed = []
        async def gen():
            for i, g in [(1,None),(2,9),(3,9),(4,None),(5,None)]:
                consumed.append(i)
                yield SimpleNamespace(id=i, grouped_id=g)
        async def run():
            iterator = self.m.stream_batches(gen())
            self.assertEqual([x.id for x in await anext(iterator)], [1])
            self.assertEqual(consumed, [1,2])
            self.assertEqual([[x.id for x in b] async for b in iterator], [[2,3],[4],[5]])
        asyncio.run(run())

if __name__ == '__main__': unittest.main()
