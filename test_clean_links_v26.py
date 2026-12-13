"""Offline regression for source URL removal, without external services."""
from types import SimpleNamespace
import importlib.util
import os
import tempfile
from pathlib import Path
from unittest.mock import patch
import sys
import types
if 'telethon' not in sys.modules:
    try:
        import telethon
    except ImportError:
        stub = types.ModuleType('telethon')
        stub.TelegramClient = object
        stub.types = types.ModuleType('telethon.types')
        for name in ('MessageMediaPhoto', 'MessageMediaDocument', 'MessageMediaWebPage', 'MessageEntityTextUrl', 'MessageEntityUrl'):
            setattr(stub.types, name, type(name, (), {}))
        sys.modules['telethon.types'] = stub.types
        session = types.ModuleType('telethon.sessions')
        session.StringSession = object
        sys.modules['telethon'] = stub
        sys.modules['telethon.sessions'] = session
with tempfile.TemporaryDirectory() as tmp:
    with patch.dict(os.environ, {'DATA_DIR': tmp}):
        spec = importlib.util.spec_from_file_location('v26_link_test', Path(__file__).with_name('tg_to_both.py'))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)

def message(text, entities=()):
    return SimpleNamespace(raw_text=text, entities=list(entities))

def entity(kind, text, label, **kw):
    start = text.index(label)
    units = lambda x: len(x.encode('utf-16-le')) // 2
    return make_entity(kind, units(text[:start]), units(label), kw)

def make_entity(kind, offset, length, kw):
    item = type(kind, (), {})()
    item.offset, item.length = offset, length
    item.__dict__.update(kw)
    return item

def test_user_example():
    text = r'На мозаике NASA из снимков MESSENGER ➜ [science.nasa.gov/photojourn...](https://vk.ru/away.php?to=https%3A%2F%2Fscience.nasa.gov%2Fphotojournal%2Fwater-ice-on-mercury%2F\&utf=1) жёлтым отмечены участки, где радар обнаружил признаки водяного льда.'
    expected = 'На мозаике NASA из снимков MESSENGER жёлтым отмечены участки, где радар обнаружил признаки водяного льда.'
    assert m.telegram_text(message(text)) == expected
    assert m.telegram_html(message(text)) == expected

def test_hidden_link_and_utf16_formatting():
    text = '🌕 NASA ➜ science.nasa.gov/photojourn... жёлтым отмечены участки.'
    link = entity('MessageEntityTextUrl', text, 'science.nasa.gov/photojourn...', url='https://example.com')
    nasa = entity('MessageEntityTextUrl', text, 'NASA', url='https://example.com')
    bold = entity('MessageEntityBold', text, 'жёлтым отмечены')
    msg = message(text, [nasa, link, bold])
    assert m.telegram_text(msg) == '🌕 NASA жёлтым отмечены участки.'
    assert m.telegram_html(msg) == '🌕 NASA <b>жёлтым отмечены</b> участки.'
    assert msg.raw_text == text

def test_markdown_anchor_kept():
    msg = message('На мозаике [NASA](https://example.org/a) видны кратеры.')
    assert m.telegram_text(msg) == 'На мозаике NASA видны кратеры.'

def test_plain_urls_and_paragraphs():
    msg = message('Текст ➜ https://example.com/a?b=1 далее.\n\n#космос')
    assert m.telegram_text(msg) == 'Текст далее.\n\n#космос'
    assert m.telegram_html(msg) == 'Текст далее.\n\n#космос'
    assert m.telegram_text(message('https://example.com')) == ''

def test_ordinary_arrow_and_bold():
    text = 'A → B & C'
    msg = message(text, [entity('MessageEntityBold', text, 'B & C')])
    assert m.telegram_text(msg) == text
    assert m.telegram_html(msg) == 'A → <b>B &amp; C</b>'

def test_teaser_keeps_generated_wall_link():
    result = m.teaser_from_batch([message('Заголовок\n\nNASA ➜ https://example.org далее.')], 123)
    assert 'example.org' not in result
    assert 'NASA далее.' in result
    assert f'https://vk.ru/wall-{m.VK_GROUP_ID}_123' in result
