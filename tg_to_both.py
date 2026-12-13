#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Единый автопостер: Telegram -> группа VK, MAX и (опционально) VK Канал.

Один вход в Telegram, одна загрузка каждого вложения из Telegram и независимые
журналы доставки для каждой площадки. VK Канал отправляет только анонс и ссылку
на уже существующую запись на стене сообщества.
VK использует исходный текст, карусель фото и комментарий от группы.
VK и MAX удаляют ссылки из исходных публикаций; MAX сохраняет текстовое форматирование HTML.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import html
import hashlib
import json
import logging
import mimetypes
import re
import os
import shlex
import shutil
import ssl
import tempfile
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlsplit

import certifi
import zlib
import requests
from dotenv import load_dotenv
from telethon import TelegramClient, types
from telethon.sessions import StringSession
import vk_story_mobile_style as vk_story_cards
import image_branding
import video_media
import x_autopost
import sys

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / '.env')

# Если добавлен TG_BOT_TOKEN, исходные посты получаем из личного диалога
# владельца с ботом, А НЕ из защищённого публичного канала.
PROTECTED_MODE = bool(os.getenv('TG_BOT_TOKEN', '').strip())
BASE_DATA_DIR = Path(os.getenv('DATA_DIR') or ('/data' if Path('/data').is_dir() else str(ROOT)))
# Отдельные журналы обязательны: ID личного чата и публичного канала независимы.
DATA_DIR = (BASE_DATA_DIR if BASE_DATA_DIR.name == 'protected_pipeline' else
            BASE_DATA_DIR / 'protected_pipeline') if PROTECTED_MODE else BASE_DATA_DIR
DATA_DIR.mkdir(parents=True, exist_ok=True)
# Обычная файловая Telegram-сессия (если не используется TG_SESSION_STRING)
# остаётся на старом месте; новые checkpoint-файлы — в DATA_DIR.
SESSION_DIR = (BASE_DATA_DIR.parent if BASE_DATA_DIR.name == 'protected_pipeline'
               else BASE_DATA_DIR) if PROTECTED_MODE else DATA_DIR

API = 'https://platform-api2.max.ru'
VK_API = 'https://api.vk.com/method/'
SOURCE = os.getenv('TG_CHANNEL', '@your_channel').strip()
VK_GROUP_ID = abs(int(os.getenv('VK_GROUP_ID', '242330237')))
VK_API_VERSION = os.getenv('VK_API_VERSION', '5.199')
# Experimental VK Channels API: confirmed only from the user's own browser request.
# Disabled by default until the explicit --test-channel command succeeds.
VK_CHANNEL_ENABLED = os.getenv('VK_CHANNEL_ENABLED', '0').strip() == '1'
# VK Stories: off by default. Enable only after deployment is verified.
VK_STORY_ENABLED = os.getenv('VK_STORY_ENABLED', '0').strip() == '1'
VK_CHANNEL_ID = -abs(int(os.getenv('VK_CHANNEL_ID', '-242342548')))
VK_CHANNEL_API_VERSION = os.getenv('VK_CHANNEL_API_VERSION', '5.289').strip()
VK_CHANNEL_CLIENT_ID = os.getenv('VK_CHANNEL_CLIENT_ID', '6287487').strip()
VK_CHANNEL_TEASER_LENGTH = max(90, min(320, int(os.getenv('VK_CHANNEL_TEASER_LENGTH', '175'))))
CHANNEL_LINK = os.getenv('CHANNEL_LINK', 'https://t.me/your_channel').strip()
COMMENT_ON_POST = os.getenv('VK_COMMENT_ON_POST', '1').strip() == '1'
VK_CAROUSEL = os.getenv('VK_CAROUSEL', '1').strip() == '1'
COMMENT_MESSAGE = os.getenv('VK_COMMENT_TEXT',
     'Подписывайся на наш Telegram-канал ➜\n{link}').replace('\\n', '\n')
MAX_STATE = DATA_DIR / 'last_telegram_id.json'      # прежний MAX checkpoint
CHECKPOINT = DATA_DIR / 'last_vk_id.json'           # прежний VK checkpoint
VK_CHANNEL_STATE = DATA_DIR / 'last_vk_channel_id.json'  # независимый журнал канала
VK_WALL_LINKS_STATE = DATA_DIR / 'vk_wall_post_links.json'  # реальные ссылки на группу для анонсов
VK_STORY_STATE = DATA_DIR / 'last_vk_story_id.json'      # независимый журнал историй
VK_STORY_BACKOFF_STATE = DATA_DIR / 'vk_story_backoff.json'  # пауза при сбое истории
VK_PHOTO_BACKOFF_STATE = DATA_DIR / 'vk_photo_upload_backoff.json'  # не долбить ВК при photo=''
VK_SAVED_PHOTO_CACHE = DATA_DIR / 'vk_saved_photo_cache.json'  # сохранённые вложения фото до создания альбома
VK_PHOTO_BACKOFF_SECONDS = min(3600, max(120, int(os.getenv('VK_PHOTO_BACKOFF_SECONDS', '900'))))
VK_STORY_BACKOFF_SECONDS = min(3600, max(120, int(os.getenv('VK_STORY_BACKOFF_SECONDS', '900'))))
VK_AUTH_BACKOFF_SECONDS = min(3600, max(60, int(os.getenv('VK_AUTH_BACKOFF_SECONDS', '900'))))
LOCAL_SESSION = str(SESSION_DIR / 'telegram_account')  # прежняя локальная сессия
POLL_SECONDS = max(5, int(os.getenv('POLL_SECONDS', '15')))
ALBUM_DELAY_SECONDS = max(8, int(os.getenv('ALBUM_DELAY_SECONDS', '12')))
BUILD_ID = '2026-12-05-V28-X-AUTOPOST'
MAX_BACKOFF_SECONDS = max(15, int(os.getenv('MAX_BACKOFF_SECONDS', '60')))
MAX_BACKOFF_STATE = DATA_DIR / 'max_retry_after.json'
MAX_MEDIA_CACHE = DATA_DIR / 'max_video_attachment_cache.json'
# Алиас members подтверждён словарём video.getPrivacyDictionary сообщества.
# Проверяем реальное значение перед загрузкой файла и публикацией на стене.
VK_VIDEO_REQUIRE_SUBSCRIBERS = os.getenv('VK_VIDEO_REQUIRE_SUBSCRIBERS', '1').strip() != '0'
VK_VIDEO_WEB_QUERY = {'v': '5.291', 'client_id': '6287487', 'vk_platform': 'web2'}
VK_VIDEO_PENDING_DIR = DATA_DIR / 'vk_pending_video'

VIDEO_SUFFIXES = {'.mp4', '.mov', '.mkv', '.webm'}
VIDEO_MIME_SUFFIX = {'video/mp4': '.mp4', 'video/quicktime': '.mov',
                     'video/x-matroska': '.mkv', 'video/webm': '.webm'}
MAX_VIDEO_BYTES = 250_000_000
LOG = log = logging.getLogger('tg_to_vk_max')



VK_AUTH_STATE = DATA_DIR / 'vk_curl_auth_state.json'
VK_AUTH_FINGERPRINT = ''
VK_AUTH_BLOCK = {}


class MaxRejected(RuntimeError):
    """Explicit API rejection; safe to retry, unlike an uncertain send."""


class MaxNotReady(MaxRejected):
    """The server confirmed that media processing is still pending."""


class VKVideoNotReady(RuntimeError):
    """The server has not confirmed video readiness."""


class MaxValidationError(ValueError):
    """Content cannot be accepted by MAX without modification."""


class VKAuthPaused(RuntimeError):
    pass


class VKVideoPrivacyError(RuntimeError):
    """VK did not confirm the requested video privacy."""


def vk_auth_init(fingerprint: str) -> None:
    global VK_AUTH_FINGERPRINT, VK_AUTH_BLOCK
    VK_AUTH_FINGERPRINT = fingerprint
    VK_AUTH_BLOCK = {}
    try:
        state = json.loads(VK_AUTH_STATE.read_text(encoding='utf-8'))
        if isinstance(state, dict) and state.get('fingerprint') == fingerprint:
            VK_AUTH_BLOCK = state
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        LOG.warning('ВК: журнал авторизации недоступен; проверь /data')
    if vk_auth_backoff_remaining():
        LOG.warning('ВК: сохранённая остановка авторизации; Telegram/MAX продолжают работу')


def vk_auth_backoff_remaining() -> int:
    if not VK_AUTH_BLOCK:
        return 0
    until = VK_AUTH_BLOCK.get('until')
    if until is None:
        return 1  # остановка до ручного восстановления доступа
    return max(0, int(float(until) - time.time() + .999))


def vk_auth_guard() -> None:
    if vk_auth_backoff_remaining():
        raise VKAuthPaused('ВК: запросы приостановлены; очередь сохранена')


def vk_auth_stop(reason: str, *, permanent: bool) -> None:
    global VK_AUTH_BLOCK
    VK_AUTH_BLOCK = {'fingerprint': VK_AUTH_FINGERPRINT, 'reason': reason,
                     'until': None if permanent else time.time() + VK_AUTH_BACKOFF_SECONDS}
    tmp = VK_AUTH_STATE.with_suffix('.tmp')
    try:
        tmp.write_text(json.dumps(VK_AUTH_BLOCK), encoding='utf-8')
        tmp.replace(VK_AUTH_STATE)
    except OSError:
        LOG.error('ВК: не удалось записать остановку в /data; она действует в текущем процессе')
    LOG.warning('ВК: %s; %s. Очередь ВК сохранена, Telegram/MAX работают независимо.',
                reason, 'остановка до восстановления доступа и замены данных авторизации'
                if permanent else 'временная пауза')
    raise VKAuthPaused('ВК: ' + reason) from None


def vk_auth_backoff_on_error(exc: BaseException) -> bool:
    return isinstance(exc, VKAuthPaused) or bool(vk_auth_backoff_remaining())


def vk_check_http(status: int, where: str) -> None:
    if status in (401, 403) or 300 <= status < 400:
        vk_auth_stop(f'{where}: HTTP {status}', permanent=True)
    if status in (408, 425, 429) or status >= 500:
        vk_auth_stop(f'{where}: HTTP {status}', permanent=False)


def vk_check_api_error(code, where: str) -> None:
    if code in (5, 14, 17, 24):
        vk_auth_stop(f'{where}: код {code}', permanent=True)
    if code in (6, 9, 10, 29):
        vk_auth_stop(f'{where}: код {code}', permanent=False)


def story_backoff_remaining() -> int:
    """Пауза при сбоях Историй, сохраняется между перезапусками Worker."""
    try:
        info = json.loads(VK_STORY_BACKOFF_STATE.read_text(encoding='utf-8'))
        return max(0, int(float(info.get('retry_after', 0)) - time.time() + 0.999))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0


def story_backoff_start() -> None:
    retry_after = time.time() + VK_STORY_BACKOFF_SECONDS
    tmp = VK_STORY_BACKOFF_STATE.with_suffix('.tmp')
    try:
        tmp.write_text(json.dumps({'retry_after':retry_after}), encoding='utf-8')
        tmp.replace(VK_STORY_BACKOFF_STATE)
    except OSError:
        LOG.warning('VK История: не удалось сохранить паузу в /data; попробуем позднее')
    LOG.warning('VK История: отложена на %d мин; MAX, стена и канал ВК работают независимо.',
                VK_STORY_BACKOFF_SECONDS // 60)


def story_backoff_clear() -> None:
    try:
        VK_STORY_BACKOFF_STATE.unlink(missing_ok=True)
    except OSError:
        LOG.warning('VK История: не удалось очистить журнал паузы')


def vk_photo_backoff_remaining() -> int:
    """Сколько секунд осталось до безопасной повторной попытки фото VK."""
    try:
        info = json.loads(VK_PHOTO_BACKOFF_STATE.read_text(encoding='utf-8'))
        until = float(info.get('retry_after', 0))
        return max(0, int(until - time.time() + .999))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0


def vk_photo_backoff_start(reason: str = 'вложение не принято загрузочным сервером', *, seconds=None) -> None:
    """Сохраняем cooldown в /data, чтобы Redeploy не заставил грузить фото сразу."""
    seconds = VK_PHOTO_BACKOFF_SECONDS if seconds is None else seconds
    until = time.time() + seconds
    tmp = VK_PHOTO_BACKOFF_STATE.with_suffix('.tmp')
    tmp.write_text(json.dumps({'retry_after': until}), encoding='utf-8')
    tmp.replace(VK_PHOTO_BACKOFF_STATE)
    LOG.warning('ВК: %s; пауза %d мин. '
                'MAX продолжает работать, ВК Канал и Истории дождутся записи.',
                reason, seconds // 60)


def vk_photo_backoff_clear() -> None:
    try:
        VK_PHOTO_BACKOFF_STATE.unlink(missing_ok=True)
    except OSError:
        # Не ломаем успешно выполненную публикацию из-за сбоя удаления журнала.
        LOG.warning('ВК: не удалось удалить журнал ожидания фото')


class VKWebTokenFromCurl:
    def __init__(self, curl_path: Path | None = None, curl_text: str | None = None):
        # Browser cookies are secrets. On cloud use only in-memory text from
        # VK_CURL_ZB64; never save them to a file, log or traceback.
        if (curl_path is None) == (curl_text is None):
            raise ValueError('Укажите ровно один источник cURL')
        self.path = None if curl_path is None else Path(curl_path).expanduser().resolve()
        if self.path is not None and not self.path.is_file():
            raise FileNotFoundError(f'Не найден файл cURL: {self.path}')
        self._curl_text = curl_text
        self._token = ''
        self._valid_until = 0.0
        self._session = requests.Session()

    @staticmethod
    def _parse(text: str):
        # A copy from Edge: "Copy as cURL (bash)". No commands are executed.
        text = text.replace('\\\r\n', ' ').replace('\\\n', ' ')
        args = shlex.split(text, posix=True)
        if not args or args[0].lower() not in ('curl', 'curl.exe'):
            raise ValueError('vk_auth.curl должен начинаться с curl; нужен формат cURL (bash)')
        url = ''
        cookies = ''
        headers = {}
        data = None
        method = 'POST'
        i = 1
        while i < len(args):
            arg = args[i]
            if arg in ('--url', '-H', '--header', '-b', '--cookie', '--data-raw', '--data', '-d', '--request', '-X'):
                i += 1
                if i >= len(args):
                    raise ValueError('Некорректный cURL: отсутствует значение после ' + arg)
                value = args[i]
                if arg == '--url':
                    url = value
                elif arg in ('-H', '--header'):
                    if ':' in value:
                        name, val = value.split(':', 1)
                        if name.lower().strip() in ('accept', 'content-type', 'origin', 'referer', 'user-agent'):
                            headers[name.strip()] = val.strip()
                elif arg in ('-b', '--cookie'):
                    cookies = value
                elif arg in ('--data-raw', '--data', '-d'):
                    data = value
                else:
                    method = value.upper()
            elif arg.startswith('https://') and not url:
                url = arg
            elif arg in ('--compressed', '--silent', '-s', '--location', '-L'):
                pass
            elif arg.startswith('-'):
                # Unknown curl flags aren't executed; fail instead of silently changing semantics.
                raise ValueError('Неподдерживаемый параметр cURL: ' + arg)
            i += 1
        parsed = urlsplit(url)
        q = parse_qs(parsed.query)
        if not (parsed.scheme == 'https' and parsed.hostname == 'login.vk.ru'
                and parsed.path in ('/', '') and q.get('act') == ['web_token']):
            raise ValueError('Разрешён только https://login.vk.ru/?act=web_token')
        if method != 'POST':
            raise ValueError('Для web_token ожидается POST-запрос')
        if not cookies:
            raise ValueError('В cURL не найден параметр -b с cookies')
        if not data:
            raise ValueError('В cURL не найден --data-raw с параметрами формы')
        fields = dict(parse_qsl(data, keep_blank_values=True))
        if not (fields.get('version') and fields.get('app_id')):
            raise ValueError('В данных запроса отсутствуют version/app_id')
        headers['Cookie'] = cookies
        headers.setdefault('Origin', 'https://vk.ru')
        headers.setdefault('Referer', 'https://vk.ru/')
        headers.setdefault('Content-Type', 'application/x-www-form-urlencoded')
        return url, headers, fields

    def token(self, force: bool = False) -> str:
        vk_auth_guard()
        # No proactive polling or forced refresh after a rejection.
        if self._token and time.monotonic() < self._valid_until:
            return self._token
        if self._curl_text is not None:
            curl_text = self._curl_text
        else:
            curl_text = self.path.read_text(encoding='utf-8-sig')
        try:
            url, headers, fields = self._parse(curl_text)
        except ValueError:
            vk_auth_stop('неверный формат cURL', permanent=True)
        try:
            response = self._session.post(url, headers=headers, data=fields,
                                          timeout=(15, 35), allow_redirects=False)
            vk_check_http(response.status_code, 'web_token')
            if response.status_code >= 400:
                vk_auth_stop(f'web_token: HTTP {response.status_code}', permanent=True)
            result = response.json()
        except requests.RequestException:
            vk_auth_stop('web_token: ошибка соединения', permanent=False)
        except ValueError:
            vk_auth_stop('web_token: неожиданный ответ', permanent=True)
        if not isinstance(result, dict) or result.get('type') != 'okay':
            vk_auth_stop('web_token отклонён ВК', permanent=True)
        details = result.get('data', {})
        token = details.get('access_token') if isinstance(details, dict) else None
        if not isinstance(token, str) or not token:
            vk_auth_stop('web_token: отсутствует токен', permanent=True)
        # VK's expires is an absolute Unix timestamp. Fall back only if absent.
        expires = details.get('expires')
        if expires is None:
            lifetime = 40 * 60
        else:
            try:
                lifetime = float(expires) - time.time()
            except (ValueError, TypeError, OverflowError):
                vk_auth_stop('web_token: неверный срок действия', permanent=True)
            if not (0 < lifetime < 366 * 86400):
                vk_auth_stop('web_token: недействительный срок действия', permanent=True)
        self._token = token
        self._valid_until = time.monotonic() + max(0, lifetime - min(60, lifetime / 10))
        return token

def required(name: str) -> str:
    val = os.getenv(name, "").strip()
    if not val:
        raise ValueError(f"Заполните {name} в файле .env")
    return val


def to_index(value: str, utf16_offset: int) -> int:
    """Telegram считает смещения в UTF-16, Python — в Unicode-символах."""
    used = 0
    for i, char in enumerate(value):
        if used >= utf16_offset:
            return i
        used += 2 if ord(char) > 0xFFFF else 1
    return len(value)


# Remove source links only from VK/MAX copies; Telegram retains the original.
_SOURCE_URL = re.compile(r'(?i)(?:https?://|www\.|t\.me/|tg://)[^\s<>"\[\]]+')
_MARKDOWN_URL = re.compile(r'\[([^\]\n]+)\]\(\s*(?:https?://|tg://|www\.|t\.me/)(?:[^()\s]|\([^()\s]*\))+\s*\)', re.I)
_URL_LABEL = re.compile(r'(?i)(?:https?://|tg://|www\.|(?:[a-z0-9-]+\.)+[a-z]{2,63}(?:[/:?#… .]|$))')
_LINK_ARROW = re.compile(r'[ \t]*[➜→➡➔➝➞➤🔗][\ufe0f]?[ \t]*$')


def clean_source_text(message):
    """Return link-free text and original-character boundary mapping for MAX entities."""
    raw = message.raw_text or ''
    removed = [False] * len(raw)

    def erase(start, end, arrow=False):
        if arrow:
            match = _LINK_ARROW.search(raw[:start])
            if match:
                start = match.start()
        for i in range(start, end):
            removed[i] = True

    for match in _MARKDOWN_URL.finditer(raw):
        label = match.group(1).strip()
        if _URL_LABEL.match(label):
            erase(*match.span(), arrow=True)
        else:
            erase(match.start(), match.start(1))
            erase(match.end(1), match.end())
    for entity in getattr(message, 'entities', None) or []:
        kind = type(entity).__name__
        if kind not in ('MessageEntityUrl', 'MessageEntityTextUrl'):
            continue
        start = to_index(raw, entity.offset)
        end = to_index(raw, entity.offset + entity.length)
        if kind == 'MessageEntityUrl' or _URL_LABEL.match(raw[start:end].strip()):
            erase(start, end, arrow=True)
    for match in _SOURCE_URL.finditer(raw):
        start, end = match.span()
        if removed[start]:
            continue
        while end > start and raw[end-1] in '.,;:!?…':
            end -= 1
        while end > start and raw[end-1] == ')' and raw[start:end].count(')') > raw[start:end].count('('):
            end -= 1
        erase(start, end, arrow=True)
    # Collapse only whitespace introduced at a removed span; preserve original paragraphs.
    i = 0
    while i < len(raw):
        if not removed[i]:
            i += 1
            continue
        left = i - 1
        while i < len(raw) and removed[i]:
            i += 1
        right = i
        if left >= 0 and raw[left] in ' \t' and right < len(raw) and raw[right] in ' \t':
            while right < len(raw) and raw[right] in ' \t':
                removed[right] = True
                right += 1
        elif right < len(raw) and raw[right] in ',.;:!?…' and left >= 0:
            while left >= 0 and raw[left] in ' \t':
                removed[left] = True
                left -= 1
        if left < 0 or raw[left] == '\n':
            while right < len(raw) and raw[right] in ' \t':
                removed[right] = True
                right += 1
        if right == len(raw) or (right < len(raw) and raw[right] == '\n'):
            while left >= 0 and raw[left] in ' \t':
                removed[left] = True
                left -= 1
        i = right
    kept = ''.join(c for i, c in enumerate(raw) if not removed[i])
    leading = len(kept) - len(kept.lstrip())
    cleaned = kept.strip()
    boundaries = [0]
    count = 0
    for drop in removed:
        count += not drop
        boundaries.append(max(0, min(len(cleaned), count - leading)))
    return cleaned, boundaries


def telegram_html(message) -> str:
    """Конвертирует Telegram entities в разрешённые MAX HTML-теги.

    Удаляет исходные ссылки; сохраняет оставшийся текст и его форматирование.
    """
    original = message.raw_text or ""
    raw, boundaries = clean_source_text(message)
    if not raw:
        return ""
    openings = defaultdict(list)
    closings = defaultdict(list)
    for order, entity in enumerate(getattr(message, "entities", None) or []):
        start = boundaries[to_index(original, entity.offset)]
        end = boundaries[to_index(original, entity.offset + entity.length)]
        if not 0 <= start < end <= len(raw):
            continue
        tag = None
        if type(entity).__name__ == "MessageEntityBold":
            tag = ("<b>", "</b>")
        elif type(entity).__name__ == "MessageEntityItalic":
            tag = ("<i>", "</i>")
        elif type(entity).__name__ == "MessageEntityUnderline":
            tag = ("<u>", "</u>")
        elif type(entity).__name__ == "MessageEntityStrike":
            tag = ("<s>", "</s>")
        elif type(entity).__name__ == "MessageEntityCode":
            tag = ("<code>", "</code>")
        elif type(entity).__name__ == "MessageEntityPre":
            tag = ("<pre>", "</pre>")
        elif type(entity).__name__ == "MessageEntityBlockquote":
            tag = ("<blockquote>", "</blockquote>")
        # Нельзя вставлять Telegram tg://user, tg-emoji или спойлер как есть:
        # для них нет гарантированно совместимого оформления в MAX.
        if tag:
            op, cl = tag
            openings[start].append((end, order, op))
            closings[end].append((start, order, cl))

    result = []
    for i in range(len(raw) + 1):
        for _start, _order, tag in sorted(
            closings[i], key=lambda item: (-item[0], -item[1])
        ):
            result.append(tag)
        for _end, _order, tag in sorted(
            openings[i], key=lambda item: (-item[0], item[1])
        ):
            result.append(tag)
        if i < len(raw):
            result.append(html.escape(raw[i]))
    return "".join(result)


def media_type(message) -> str | None:
    if isinstance(message.media, types.MessageMediaPhoto):
        return "image"
    if isinstance(message.media, types.MessageMediaDocument):
        mime = (getattr(message.file, "mime_type", "") or "").lower()
        if mime.startswith("video/"):
            return "video"
        if image_branding.is_image_document(mime, getattr(message.file, 'name', '') or '') or mime.startswith("image/"):
            return "image"
        if mime in ('', 'application/octet-stream') and Path(getattr(message.file, 'name', '') or '').suffix.lower() in VIDEO_SUFFIXES:
            return "video"
        if mime.startswith("audio/"):
            return "audio"
        return "file"
    return None


class StreamingUpload:
    """One multipart file with known Content-Length, streaming from disk."""
    def __init__(self, path: Path, field: str):
        self.path = Path(path)
        boundary = uuid.uuid4().hex
        # Do not place an arbitrary source filename in a multipart header.
        suffix = self.path.suffix.lower()
        filename = 'media' + (suffix if re.fullmatch(r'\.[a-z0-9]{1,10}', suffix) else '')
        mime = mimetypes.guess_type(filename)[0] or 'application/octet-stream'
        self.content_type = 'multipart/form-data; boundary=' + boundary
        self.head = (f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; '
                     f'filename="{filename}"\r\nContent-Type: {mime}\r\n\r\n').encode('ascii')
        self.tail = f'\r\n--{boundary}--\r\n'.encode('ascii')
        self.size = self.path.stat().st_size
        if self.size <= 0:
            raise ValueError('Пустой файл вложения')

    def __len__(self):
        return len(self.head) + self.size + len(self.tail)

    def __iter__(self):
        yield self.head
        with self.path.open('rb') as f:
            while chunk := f.read(256 * 1024):
                yield chunk
        yield self.tail



class MaxClient:
    def __init__(self, token: str, chat_id: int):
        self.token = token
        self.chat_id = chat_id
        self.http = requests.Session()
        self.http.headers.update({"Authorization": token})
        # Отдельный набор доверенных сертификатов для запросов этого бота.
        # Сертификат поступает через Env vars (сохранённый публичный сертификат),
        # поэтому не надо отключать проверку TLS или доверять CA всей системе.
        ca_der_b64 = os.getenv("MAX_ROOT_CERT_B64", "").strip()
        if ca_der_b64:
            try:
                ca_pem = ssl.DER_cert_to_PEM_cert(base64.b64decode(ca_der_b64, validate=True))
            except Exception as exc:
                raise ValueError("MAX_ROOT_CERT_B64: нужен base64 DER-сертификат") from exc
            target = Path(tempfile.gettempdir()) / "tg_max_ca_bundle.pem"
            target.write_bytes(Path(certifi.where()).read_bytes() + b"\n" + ca_pem.encode("ascii"))
            self.http.verify = str(target)

    def upload(self, path: Path, kind: str) -> dict:
        if kind == 'video' and path.stat().st_size > MAX_VIDEO_BYTES:
            raise ValueError('MAX: видео превышает лимит 250 МБ; отправь уменьшенный файл')
        response = self.http.post(
            API + "/uploads", params={"type": kind}, timeout=(15, 40), allow_redirects=False
        )
        if not 200 <= response.status_code < 300:
            raise RuntimeError(f"MAX: запрос загрузки HTTP {response.status_code}")
        payload = response.json()
        upload_url = payload["url"]
        # Токен MAX не отправляем на произвольные хосты.
        hostname = (urlsplit(upload_url).hostname or "").lower()
        allowed = ("oneme.ru", "okcdn.ru")
        if not any(hostname == d or hostname.endswith("." + d) for d in allowed):
            raise RuntimeError("Неожиданный адрес MAX для загрузки: " + hostname)

        media_headers = {"Authorization": self.token} if (
            hostname == "oneme.ru" or hostname.endswith(".oneme.ru")
        ) else {}
        if urlsplit(upload_url).scheme != 'https':
            raise RuntimeError('MAX: сервер загрузки не HTTPS')
        body = StreamingUpload(path, 'data')
        try:
            response = requests.post(
                upload_url,
                headers={**media_headers, 'Content-Type': body.content_type},
                data=body,
                timeout=(20, 900 if kind == 'video' else 240),
                verify=self.http.verify, allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise RuntimeError(f'MAX: ошибка загрузки ({type(exc).__name__})') from None
        if not 200 <= response.status_code < 300:
            raise RuntimeError(f'MAX: загрузка HTTP {response.status_code}')

        def token_from(value):
            if isinstance(value, dict):
                if isinstance(value.get("token"), str):
                    return value["token"]
                for item in value.values():
                    found = token_from(item)
                    if found:
                        return found
            elif isinstance(value, list):
                for item in value:
                    found = token_from(item)
                    if found:
                        return found
            return None

        file_token = payload.get("token")
        if not file_token:
            try:
                file_token = token_from(response.json())
            except ValueError:
                pass
        if not file_token:
            raise RuntimeError(f"MAX не вернул токен вложения для {path.name}")
        return {"type": kind, "payload": {"token": file_token}}

    def send(self, text: str, attachments: list[dict]):
        data = {"text": text, "attachments": attachments, "format": "html"}
        attempts = 1  # retry on the next scan, not inside a shared publication batch
        for attempt in range(attempts):
            # Never automatically retry a timeout, lost response, 5xx or malformed
            # success: the message may already exist. Caller has persisted intent.
            response = self.http.post(API + "/messages", params={"chat_id": self.chat_id},
                                      json=data, timeout=(15, 45), allow_redirects=False)
            status = response.status_code
            if 200 <= status < 300:
                result = response.json()
                if not isinstance(result, dict) or not isinstance(result.get("message"), dict) or not result['message']:
                    raise RuntimeError("MAX: ответ не подтверждает публикацию")
                return result
            try:
                error = response.json()
            except ValueError:
                error = None
            not_ready = isinstance(error, dict) and error.get('code') == 'attachment.not.ready'
            if status == 400 and not_ready:
                raise MaxNotReady('MAX: attachment.not.ready; токен сохранён для следующей попытки')
            if status in {400, 401, 403, 404, 405, 413, 415, 422, 429}:
                raise MaxRejected(f"MAX: HTTP {status}")
            raise RuntimeError(f"MAX: неопределённый результат HTTP {status}")


def env_required(name: str) -> str:
    value = os.getenv(name, '').strip()
    if not value:
        raise ValueError('Не задана переменная ' + name)
    return value


def check_token(name: str, token: str) -> str:
    if not token:
        return ''
    # Never accept raw browser/session data or full cURL commands as a token.
    if any(ch.isspace() for ch in token) or token.startswith(('curl ', 'Cookie:', '-b ')):
        raise ValueError(f'{name}: нужен только токен VK API, не cURL/cookie/заголовки')
    return token


def checkpoint_read() -> dict:
    """Old {'last_id': N} checkpoint files remain supported."""
    if not CHECKPOINT.exists():
        return {}
    data = json.loads(CHECKPOINT.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise ValueError('Некорректный last_vk_id.json: ожидался объект')
    return data


def checkpoint_load() -> int | None:
    data = checkpoint_read()
    return int(data['last_id']) if 'last_id' in data else None


def checkpoint_save(mid: int, pending_comment: dict | None = None) -> None:
    """Write atomically. Store a just-published VK post before attempting comment."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    data: dict[str, object] = {'last_id': int(mid)}
    if pending_comment is not None:
        data['pending_comment'] = pending_comment
    tmp = CHECKPOINT.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    tmp.replace(CHECKPOINT)


def read_channel_last_id() -> int | None:
    if not VK_CHANNEL_STATE.exists():
        return None
    obj = json.loads(VK_CHANNEL_STATE.read_text(encoding='utf-8'))
    if not isinstance(obj, dict) or 'last_id' not in obj:
        raise ValueError('Некорректный last_vk_channel_id.json')
    return int(obj['last_id'])


def save_channel_last_id(mid: int):
    VK_CHANNEL_STATE.parent.mkdir(parents=True, exist_ok=True)
    temp = VK_CHANNEL_STATE.with_suffix('.tmp')
    temp.write_text(json.dumps({'last_id': int(mid)}, ensure_ascii=False), encoding='utf-8')
    temp.replace(VK_CHANNEL_STATE)


def story_checkpoint_read() -> dict:
    """Независимый прогресс историй. pending защищает от повторов при сбое после save."""
    if not VK_STORY_STATE.exists():
        return {}
    data = json.loads(VK_STORY_STATE.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise ValueError('Некорректный last_vk_story_id.json')
    if 'last_id' in data:
        data['last_id'] = int(data['last_id'])
    pending = data.get('pending')
    if pending is not None and (not isinstance(pending, dict) or
                                not {'telegram_id', 'post_id'} <= pending.keys()):
        raise ValueError('Некорректная незавершённая публикация истории')
    return data


def story_checkpoint_load() -> int | None:
    progress = story_checkpoint_read()
    return int(progress['last_id']) if 'last_id' in progress else None


def story_checkpoint_save(mid: int, pending: dict | None = None) -> None:
    data = {'last_id': int(mid)}
    if pending is not None:
        data['pending'] = {'telegram_id': int(pending['telegram_id']),
                           'post_id': int(pending['post_id'])}
    temp = VK_STORY_STATE.with_suffix('.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    temp.replace(VK_STORY_STATE)


def resolve_story_pending(action: str):
    """Только после ручной проверки истории в группе: confirm=уже есть, retry=точно нет."""
    progress = story_checkpoint_read()
    pending = progress.get('pending')
    if not pending:
        print('VK История: незавершённых публикаций нет.')
        return
    if action == 'confirm':
        story_checkpoint_save(max(int(progress['last_id']), int(pending['telegram_id'])))
        print('VK История: отметили уже опубликованную историю и продолжили журнал.')
    elif action == 'retry':
        story_checkpoint_save(int(progress['last_id']))
        print('VK История: сняли блокировку, повторим публикацию при следующем проходе.')
    else:
        raise ValueError('Неизвестное действие: ' + action)


def wall_post_links_load() -> dict:
    """Сопоставление конечного Telegram ID с реальным post_id в группе ВК.

    Отдельно от last_vk_id.json: его исторический формат не изменяем.
    Информация сохраняется СРАЗУ после wall.post, до комментария.
    """
    if not VK_WALL_LINKS_STATE.exists():
        return {}
    data = json.loads(VK_WALL_LINKS_STATE.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise ValueError('Файл vk_wall_post_links.json повреждён')
    return data


def wall_post_links_save(last_telegram_id: int, post_id: int, photo_attachment: str = '') -> None:
    data = wall_post_links_load()
    data[str(int(last_telegram_id))] = {
        'post_id': int(post_id),
        'first_photo': photo_attachment or '',
    }
    VK_WALL_LINKS_STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = VK_WALL_LINKS_STATE.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    tmp.replace(VK_WALL_LINKS_STATE)


def wall_post_for_batch(batch: list) -> dict | None:
    return wall_post_links_load().get(str(int(batch[-1].id)))


def teaser_from_batch(batch: list, wall_post_id: int) -> str:
    """Пишем короткую затравку без придумывания фактов и без полного текста.

    Сохраняем первый заголовок и сокращаем ТОЛЬКО первый информативный
    абзац. Хештеги, Telegram-подписка и остальные абзацы не копируются.
    """
    source_text = '\n\n'.join(telegram_text(m) for m in batch if m.raw_text)
    source_text = source_text.replace('\r', '')
    source_text = re.sub(r'[\u200b\u200c\u200d\ufeff\u2800]', '', source_text)
    lines = []
    for raw_line in source_text.splitlines():
        line = raw_line.strip()
        if not line or re.match(r'^#[^\s]+', line):
            continue
        if re.match(r'(?i)^(?:подписывайся|подпишись|https?://t\.me/|t\.me/)', line):
            continue
        lines.append(line)
    headline = lines[0] if lines else 'Новая публикация «Космос на ладони»'
    headline = headline[:170].rstrip() + ('…' if len(headline) > 170 else '')
    body = ' '.join(lines[1:]).strip()
    if body:
        # Достаточно небольшого фрагмента, чтобы заинтересовать читателя.
        limit = VK_CHANNEL_TEASER_LENGTH
        if len(body) > limit:
            cut = body[:limit].rstrip()
            last_space = cut.rfind(' ')
            if last_space >= limit * 0.65:
                cut = cut[:last_space]
            body = cut.rstrip(' ,.;:-') + '…'
        elif len(lines) > 2:
            # Сложный текст: даже короткий начальный абзац не означает
            # полное раскрытие темы. Ссылка ведёт к остальному материалу.
            body = body[:limit]
    wall_url = f'https://vk.ru/wall-{VK_GROUP_ID}_{int(wall_post_id)}'
    teaser = headline
    if body:
        teaser += '\n\n' + body
    teaser += '\n\nЧитать полную публикацию ➜\n' + wall_url
    return teaser


def telegram_text(message) -> str:
    """VK copy without source URLs; preserve meaningful anchor text."""
    return clean_source_text(message)[0]


def vk_video_metadata(text: str) -> tuple[str, str]:
    """Use the full album caption, with the first nonempty line as the title."""
    cleaned = text.strip()
    if not cleaned:
        return 'Космос на ладони', ''
    lines = cleaned.splitlines()
    headline = lines[0].strip()
    title = headline[:100].rstrip()
    description = '\n'.join(lines[1:]).strip()
    # Keep one-line captions and unusually long headlines in the description too.
    if not description or len(headline) > 100:
        description = cleaned
    return title, description[:5000].rstrip()


def comment_text() -> str:
    return COMMENT_MESSAGE.replace('{link}', CHANNEL_LINK).strip()


def is_photo(message) -> bool:
    if isinstance(message.media, types.MessageMediaPhoto):
        return True
    if isinstance(message.media, types.MessageMediaDocument):
        if getattr(message, 'sticker', None) or getattr(message, 'gif', None):
            return False
        mime = getattr(message.file, 'mime_type', '') or ''
        if image_branding.enabled():
            return image_branding.is_image_document(mime, getattr(message.file, 'name', '') or '')
        return mime.lower() in ('image/jpeg', 'image/png')
    return False


def _privacy_alias(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list) and len(value) == 1:
        return _privacy_alias(value[0])
    if isinstance(value, dict):
        # Actual getVideoForEdit returns category and explicit exception lists.
        # Do not accept custom exceptions or contradictory fields as members-only.
        if 'lists' in value:
            lists = value['lists']
            if not isinstance(lists, dict) or set(lists) != {'allowed', 'excluded'}:
                return None
            if any(lists[key] != [] for key in ('allowed', 'excluded')):
                return None
        vals = [value[k] for k in ('category', 'alias', 'type', 'value') if k in value]
        if vals and all(isinstance(v, str) and v == vals[0] for v in vals):
            return vals[0]
    return None


def video_members_confirmed(response) -> bool:
    """Fail closed: only explicit, unambiguous aliases for both settings count."""
    if not isinstance(response, dict):
        return False
    pairs = []
    for node in (response, response.get('video'), response.get('item')):
        if not isinstance(node, dict):
            continue
        if 'privacy_view' in node or 'privacy_comment' in node:
            pairs.append((_privacy_alias(node.get('privacy_view')), _privacy_alias(node.get('privacy_comment'))))
        privacy = node.get('privacy')
        if isinstance(privacy, dict) and ('view' in privacy or 'comment' in privacy):
            pairs.append((_privacy_alias(privacy.get('view')), _privacy_alias(privacy.get('comment'))))
    return bool(pairs) and all(pair == ('members', 'members') for pair in pairs)


def video_pending_path(message_id: int) -> Path:
    key = hashlib.sha256(f'{VK_GROUP_ID}:{SOURCE}:{int(message_id)}'.encode()).hexdigest()
    return VK_VIDEO_PENDING_DIR / (key + '.json')


def video_pending_read(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    if not isinstance(value, dict) or value.get('stage') not in ('allocated', 'uploading', 'uploaded'):
        raise RuntimeError('ВК Видео: повреждён журнал незавершённой загрузки')
    return value


def video_pending_write(path: Path, value: dict) -> None:
    # Signed upload URL is a secret. Never log it; private state on persistent disk only.
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix='.video-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as file:
            json.dump(value, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(filename, path)
    finally:
        Path(filename).unlink(missing_ok=True)


class VK:
    def __init__(self):
        self.explicit_user_token = check_token('VK_USER_TOKEN', os.getenv('VK_USER_TOKEN', '').strip())
        self.group_token = check_token('VK_GROUP_TOKEN', os.getenv('VK_GROUP_TOKEN', '').strip())
        path = os.getenv('VK_CURL_FILE', '').strip()
        packed = os.getenv('VK_CURL_ZB64', '').strip()
        if packed and path:
            raise ValueError('Уберите VK_CURL_FILE: в облаке уже задан VK_CURL_ZB64')
        if packed:
            # Decode the locally generated zlib+base64 representation, not
            # encryption. Keep browser session material out of source archive.
            try:
                raw = base64.b64decode(packed, validate=True)
                decoder = zlib.decompressobj()
                curl_bytes = decoder.decompress(raw, 200001)
                if len(curl_bytes) > 200000 or not decoder.eof or decoder.unused_data:
                    raise ValueError('unexpected size or corrupt payload')
                curl_text = curl_bytes.decode('utf-8-sig')
            except (ValueError, UnicodeDecodeError, zlib.error) as exc:
                raise ValueError('VK_CURL_ZB64 некорректен: создайте его заново из vk_auth.curl') from None
            self.web_auth = VKWebTokenFromCurl(curl_text=curl_text)
            # A short fingerprint of a high-entropy packed credential value.
            # Never log the value itself, cookies or access tokens.
            LOG.info('VK авторизация: VK_CURL_ZB64, контрольный код %s%s',
                     hashlib.sha256(packed.encode('ascii')).hexdigest()[:16],
                     ' (перекрыт VK_USER_TOKEN)' if self.explicit_user_token else '')
        elif path:
            file_path = Path(path)
            if not file_path.is_absolute():
                file_path = ROOT / file_path
            self.web_auth = VKWebTokenFromCurl(file_path)
        else:
            self.web_auth = None
        if not (self.explicit_user_token or self.web_auth or self.group_token):
            raise ValueError('Нужен VK_CURL_FILE, VK_USER_TOKEN или VK_GROUP_TOKEN')
        credential = [self.explicit_user_token, self.group_token]
        if self.web_auth:
            try:
                text = (self.web_auth._curl_text if self.web_auth._curl_text is not None
                        else self.web_auth.path.read_text(encoding='utf-8-sig'))
                _, headers, _ = self.web_auth._parse(text)
                credential.append(headers['Cookie'])
            except (OSError, ValueError):
                credential.append(packed or path)
        vk_auth_init(hashlib.sha256(json.dumps(credential).encode('utf-8')).hexdigest())
        self.http = requests.Session()
        if self.explicit_user_token:
            LOG.info('VK авторизация: используется VK_USER_TOKEN (приоритет над VK_CURL_ZB64)')
        elif self.web_auth and path:
            LOG.info('VK авторизация: используется VK_CURL_FILE')

    def user_token(self, force: bool = False) -> str:
        vk_auth_guard()
        if self.explicit_user_token:
            return self.explicit_user_token
        if self.web_auth:
            return self.web_auth.token(force=force)
        return ''

    def method(self, method: str, user: bool = True, *, _query: dict | None = None, **params):
        vk_auth_guard()
        token = self.user_token() if user else (self.group_token or self.user_token())
        if not token:
            raise ValueError('VK API не получил допустимый токен')
        try:
            res = self.http.post(VK_API + method,
                                 **({'params': _query} if _query else {}),
                                 data={'access_token': token, **({} if _query else {'v': VK_API_VERSION}), **params},
                                 timeout=(15, 50), allow_redirects=False)
            vk_check_http(res.status_code, method)
            res.raise_for_status()
            payload = res.json()
        except (requests.RequestException, ValueError):
            vk_auth_stop(f'{method}: ошибка соединения или ответа', permanent=False)
        if isinstance(payload, dict) and 'response' in payload:
            return payload['response']
        error = payload.get('error', {}) if isinstance(payload, dict) else {}
        code = error.get('error_code', 'unknown') if isinstance(error, dict) else 'unknown'
        vk_check_api_error(code, method)
        # Keep only the specific non-secret message used by photo fallback.
        if code == 100 and 'photo is undefined' in str(error.get('error_msg', '')):
            raise RuntimeError(f'VK {method}: ошибка 100: photo is undefined')
        raise RuntimeError(f'VK {method}: ошибка {code if isinstance(code, int) else "unknown"}')

    def channel_post(self, text: str, attachments: list[str], guid: str):
        """EXPERIMENTAL: VK Channels method observed from VK's browser client.

        Not covered by the public VK API schema. Do not enable this method until
        --test-channel succeeds. It may be unavailable for some tokens/accounts.
        No browser cookies, API token, or request body are logged.
        """
        if not (self.explicit_user_token or self.web_auth):
            raise RuntimeError('VK Канал: нужен пользовательский токен/web_token')
        if not text.strip() and not attachments:
            raise ValueError('VK Канал: пустая публикация')
        url = VK_API + 'channels.sendMessage'
        payload = {
            'channel_id': VK_CHANNEL_ID,
            'message': text,
            'attachments': ','.join(attachments),
            'close_comments': 1,  # Запретить комментарии под анонсами в VK Канале
            'mark_as_ads': 0,
            'mute_notifications': 0,
            'signed': 0,
            'is_donut_photos': 0,
            'guid': guid,
        }
        vk_auth_guard()
        for attempt in range(1):
            token = self.user_token()
            params = {'v': VK_CHANNEL_API_VERSION, 'client_id': VK_CHANNEL_CLIENT_ID}
            # Send access_token only in POST body, never the URL.
            try:
                res = self.http.post(
                    url, params=params, data={**payload, 'access_token': token},
                    timeout=(15, 45), allow_redirects=False,
                )
                vk_check_http(res.status_code, 'channels.sendMessage')
                res.raise_for_status()
                result = res.json()
            except (requests.RequestException, ValueError):
                vk_auth_stop('VK Канал: ошибка соединения или ответа', permanent=False)
            if not isinstance(result, dict):
                raise RuntimeError('VK Канал: неожиданный тип ответа')
            if 'response' in result:
                return result['response']
            err = result.get('error', {})
            code = err.get('error_code') if isinstance(err, dict) else None
            vk_check_api_error(code, 'channels.sendMessage')
            raise RuntimeError('VK Канал: ошибка API %s' % (code if isinstance(code, int) else 'unknown'))
        raise RuntimeError('VK Канал: авторизация не прошла')

    def upload_photo(self, path: Path) -> str:
        """Upload an unchanged JPEG/PNG file to VK, validating the upload server reply.

        Some VK upload servers temporarily respond with photo="". Sending that
        to photos.saveWallPhoto gives error 100 (photo is undefined).
        """
        if not (self.explicit_user_token or self.web_auth):
            raise RuntimeError('Для загрузки фото нужен пользовательский токен или рабочий web_token')

        ext = path.suffix.lower()
        mime_types = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png'}
        if ext not in mime_types:
            raise ValueError('Поддерживаются только JPEG и PNG: ' + path.name)
        if not path.is_file() or path.stat().st_size == 0:
            raise ValueError('Фотография отсутствует или пуста: ' + path.name)

        with path.open('rb') as source:
            signature = source.read(8)
        if ext in ('.jpg', '.jpeg') and not signature.startswith(b'\xff\xd8\xff'):
            raise ValueError('Файл имеет расширение JPEG, но его содержимое не JPEG: ' + path.name)
        if ext == '.png' and signature != b'\x89PNG\r\n\x1a\n':
            raise ValueError('Файл имеет расширение PNG, но его содержимое не PNG: ' + path.name)

        trusted_hosts = ('vk.com', 'vk.ru', 'vk-cdn.net', 'userapi.com', 'okcdn.ru', 'mycdn.me')
        # VK SDKs are not consistent on the multipart field name. The official
        # Python vk_api uploader for wall photos uses "file0". Older examples
        # also use "photo" or "file1". When the server returns photo="",
        # retry with the next field and a FRESH upload URL.
        multipart_fields = ('file0', 'photo', 'file1')
        attempts = len(multipart_fields)
        empty_photo_count = 0
        for attempt, multipart_field in enumerate(multipart_fields, start=1):
            upload_info = self.method('photos.getWallUploadServer', group_id=VK_GROUP_ID)
            url = upload_info.get('upload_url', '')
            parsed = urlsplit(url)
            host = (parsed.hostname or '').lower()
            if parsed.scheme != 'https' or not any(
                host == trusted or host.endswith('.' + trusted) for trusted in trusted_hosts
            ):
                raise RuntimeError('Неожиданный хост сервера загрузки VK: ' + host)

            # Different VK wall upload servers have been observed to handle
            # multipart keys differently. Never concatenate or log the signed URL.
            try:
                with path.open('rb') as fh:
                    upload = self.http.post(
                        url,
                        files={multipart_field: (path.name, fh, mime_types[ext])},
                        timeout=(20, 180), allow_redirects=False,
                    )
                if 300 <= upload.status_code < 400:
                    raise RuntimeError("VK: перенаправление при загрузке фото запрещено")
                upload.raise_for_status()
                result = upload.json()
            except (requests.RequestException, ValueError) as exc:
                # Transient upload errors are common. Retry with a fresh upload
                # URL; never print that URL or the response (they may be secret).
                status = getattr(getattr(exc, 'response', None), 'status_code', None)
                retryable = (
                    isinstance(exc, (requests.Timeout, requests.ConnectionError))
                    or isinstance(exc, requests.HTTPError) and (
                        status in (405, 408, 425, 429) or status is not None and status >= 500
                    )
                )
                detail = f'HTTP {status}' if status is not None else type(exc).__name__
                if retryable and attempt < attempts:
                    LOG.warning('Временная ошибка загрузки фото в ВК (%s, попытка %d/%d); повторяю',
                                detail, attempt, attempts)
                    time.sleep(3 * attempt)
                    continue
                raise RuntimeError(
                    'Не удалось загрузить фото на сервер ВК '
                    f'({detail}, попытка {attempt}/{attempts}); '
                    'публикация не отмечена обработанной'
                ) from None

            if not isinstance(result, dict):
                raise RuntimeError('Сервер загрузки ВК вернул ответ неожиданного типа')
            if result.get('error'):
                # Do not dump the entire response: it may contain sensitive data.
                raise RuntimeError('Сервер загрузки ВК сообщил об ошибке; '
                                   f'тип ответа: {type(result["error"]).__name__}')

            photo_data = result.get('photo')
            if isinstance(photo_data, (dict, list)):
                photo_data = json.dumps(photo_data, ensure_ascii=False, separators=(',', ':'))
            if isinstance(photo_data, str):
                photo_data = photo_data.strip()
            valid_photo = isinstance(photo_data, str) and photo_data.lower() not in (
                '', 'undefined', 'null', '[]', '{}', 'false'
            )
            server = result.get('server')
            photo_hash = result.get('hash')
            if not valid_photo or server is None or not photo_hash:
                if not valid_photo and server is not None and photo_hash:
                    empty_photo_count += 1
                # Only safe diagnostics: names, types and lengths, never values.
                LOG.warning(
                    'ВК вернул неполные данные фото (попытка %d/%d, поле %s): '
                    'поля=%s, тип photo=%s, длина photo=%d, server=%s, hash=%s',
                    attempt, attempts, multipart_field,
                    ','.join(sorted(map(str, result.keys()))),
                    type(result.get('photo')).__name__,
                    len(str(result.get('photo') or '')),
                    bool(server is not None), bool(photo_hash),
                )
            else:
                try:
                    photos = self.method(
                        'photos.saveWallPhoto', group_id=VK_GROUP_ID,
                        server=server, photo=photo_data, hash=photo_hash,
                    )
                except RuntimeError as exc:
                    if 'ошибка 100' not in str(exc) or 'photo is undefined' not in str(exc):
                        raise
                    LOG.warning('ВК отклонил загруженное фото (ошибка 100); '
                                'попытка %d/%d', attempt, attempts)
                else:
                    if not isinstance(photos, list) or not photos or not isinstance(photos[0], dict):
                        raise RuntimeError('photos.saveWallPhoto не вернул объект фото')
                    photo = photos[0]
                    if 'owner_id' not in photo or 'id' not in photo:
                        raise RuntimeError('photos.saveWallPhoto вернул фото без owner_id/id')
                    attachment = f"photo{photo['owner_id']}_{photo['id']}"
                    if photo.get('access_key'):
                        attachment += '_' + photo['access_key']
                    vk_photo_backoff_clear()
                    return attachment

            if attempt < attempts:
                time.sleep(3 * attempt)

        if empty_photo_count >= 2:
            # Такую реакцию сервера наблюдали при кратковременных сбоях VK;
            # мгновенные повторы и повторное скачивание Telegram не помогают.
            vk_photo_backoff_start()
        raise RuntimeError(
            'ВК не смог подготовить фотографию после трёх попыток. '
            'Публикация не отмечена обработанной; автоотправка продолжится после паузы.'
        )

    def _video_privacy_read(self, owner: int, video_id: int) -> bool:
        response = self.method('video.getVideoForEdit', _query=VK_VIDEO_WEB_QUERY,
                               owner_id=owner, video_id=video_id)
        return video_members_confirmed(response)

    def ensure_video_members(self, attachment: str, title: str, description: str) -> str:
        """Never return a link-access key for a members-only wall attachment."""
        match = re.fullmatch(r'video(-?\d+)_(\d+)(?:_[A-Za-z0-9]+)?', attachment)
        if not match or int(match[1]) != -VK_GROUP_ID or int(match[2]) <= 0:
            raise RuntimeError('ВК Видео: некорректный ID для проверки приватности')
        owner, video_id = int(match[1]), int(match[2])
        if not self._video_privacy_read(owner, video_id):
            edited = self.method('video.edit', _query=VK_VIDEO_WEB_QUERY,
                                 owner_id=owner, video_id=video_id,
                                 name=(title.strip() or 'Космос на ладони')[:100],
                                 desc=description.strip()[:5000],
                                 privacy_view='members', privacy_comment='members')
            if not (edited == 1 or isinstance(edited, dict) and edited.get('success') == 1):
                raise VKVideoPrivacyError('ВК Видео: video.edit не подтвердил сохранение приватности')
            if not self._video_privacy_read(owner, video_id):
                raise VKVideoPrivacyError('ВК Видео: режим members не подтверждён ответом video.getVideoForEdit; очередь сохранена')
        LOG.info('ВК Видео: просмотр и комментарии = members, ID %d', video_id)
        return f'video{owner}_{video_id}'

    def upload_video(self, path: Path, title: str = '', description: str = '', *, message_id: int | None = None) -> str:
        """Allocate, verify privacy before uploading, then verify again before wall.post."""
        vk_auth_guard()
        if path.suffix.lower() not in VIDEO_SUFFIXES:
            raise ValueError('ВК: неподдерживаемый формат видео')
        body = StreamingUpload(video_media.upload_path(path), 'video_file')
        strict = VK_VIDEO_REQUIRE_SUBSCRIBERS
        pending = video_pending_path(message_id) if strict and message_id is not None else None
        state = video_pending_read(pending) if pending else None
        digest = _saved_photo_digest(path) if pending else None
        if state and state.get('digest') != digest:
            raise RuntimeError('ВК Видео: файл отличается от сохранённой незавершённой загрузки')
        if state is None:
            params = dict(group_id=VK_GROUP_ID, wallpost=0,
                          name=(title.strip() or 'Космос на ладони')[:100],
                          description=description.strip()[:5000])
            if strict:
                params.update(privacy_view='members', privacy_comment='members')
            info = self.method('video.save', **params)
            if not isinstance(info, dict):
                raise RuntimeError('ВК: video.save не вернул данные')
            owner, video_id = int(info['owner_id']), int(info['video_id'])
            if owner != -VK_GROUP_ID or video_id <= 0:
                raise RuntimeError('ВК: video.save вернул видео не нашего сообщества')
            state = {'owner_id': owner, 'video_id': video_id, 'url': info.get('upload_url', ''),
                     'stage': 'allocated', 'digest': digest}
            if pending:
                video_pending_write(pending, state)
        else:
            info = {}
        owner, video_id = int(state['owner_id']), int(state['video_id'])
        if owner != -VK_GROUP_ID or video_id <= 0:
            raise RuntimeError('ВК Видео: неверный ID в журнале загрузки')
        attachment = f'video{owner}_{video_id}'
        if state['stage'] == 'uploaded':
            return self.ensure_video_members(attachment, title, description)
        if state['stage'] != 'allocated':
            raise RuntimeError('ВК Видео: результат загрузки неопределён; проверь видео в ВК перед повтором')
        if strict:
            # Не передаём сам файл, пока API не подтвердит режим members.
            self.ensure_video_members(attachment, title, description)
        url = state['url']
        parsed = urlsplit(url)
        host = (parsed.hostname or '').lower()
        trusted = ('vk.com', 'vk.ru', 'vk-cdn.net', 'userapi.com', 'okcdn.ru', 'mycdn.me', 'vkvideo.ru')
        if parsed.scheme != 'https' or not any(host == d or host.endswith('.' + d) for d in trusted):
            raise RuntimeError('ВК: неожиданный сервер загрузки видео')
        if pending:
            state['stage'] = 'uploading'
            video_pending_write(pending, state)
        try:
            response = requests.post(url, data=body, headers={'Content-Type': body.content_type},
                                     timeout=(20, 900), allow_redirects=False)
            vk_check_http(response.status_code, 'загрузка видео')
            response.raise_for_status()
            result = response.json()
        except (requests.RequestException, ValueError):
            vk_auth_stop('загрузка видео: ошибка сети или ответа', permanent=False)
        if not isinstance(result, dict) or not result or result.get('error') or result.get('error_code'):
            code = result.get('error_code') if isinstance(result, dict) else None
            if isinstance(result, dict) and isinstance(result.get('error'), dict):
                code = result['error'].get('error_code', code)
            vk_check_api_error(code, 'загрузка видео')
            raise RuntimeError('ВК: сервер не подтвердил загрузку видео')
        if not any(k in result for k in ('video_id', 'size', 'video_hash')) or (
                'size' in result and int(result['size']) <= 0):
            raise RuntimeError('ВК: нет подтверждения файла видео')
        if int(result.get('video_id', video_id)) != video_id or int(result.get('owner_id', owner)) != owner:
            raise RuntimeError('ВК: идентификатор загруженного видео не совпадает')
        if strict:
            if pending:
                state['stage'] = 'uploaded'
                state.pop('url', None)
                video_pending_write(pending, state)
            return self.ensure_video_members(attachment, title, description)
        key = result.get('access_key') or info.get('access_key') or ''
        if isinstance(key, str) and re.fullmatch(r'[A-Za-z0-9]+', key):
            attachment += '_' + key
        return attachment


    def ensure_video_ready(self, attachment: str) -> None:
        match = re.fullmatch(r'video(-?\d+)_(\d+)(?:_[A-Za-z0-9]+)?', attachment)
        if not match or int(match[1]) != -VK_GROUP_ID:
            raise VKVideoNotReady('ВК Видео: неверный ID для проверки готовности')
        owner, vid = int(match[1]), int(match[2])
        response = self.method('video.get', owner_id=owner, videos=f'{owner}_{vid}', count=1)
        items = response.get('items', []) if isinstance(response, dict) else []
        video = next((v for v in items if isinstance(v, dict) and v.get('id') == vid and v.get('owner_id') == owner), {})
        duration = video.get('duration', 0)
        flags = ('processing', 'converting', 'content_restricted', 'error', 'error_code')
        blocked = (any(video.get(flag) not in (None, False, 0, '0', '') for flag in flags)
                   or ('can_play' in video and video['can_play'] in (False, 0, '0')))
        # video.get may not expose stream URLs to the caller. A generated first
        # frame and a player, or a stream URL, are positive processing signals.
        files = video.get('files')
        stream = isinstance(files, dict) and any(isinstance(v, str) and v.startswith('https://') for k, v in files.items() if k.startswith(('mp4_', 'hls', 'dash')))
        player = isinstance(video.get('player'), str) and video['player'].startswith('https://')
        frame = bool(video.get('first_frame'))
        if blocked or not isinstance(duration, (int, float)) or duration <= 0 or not (stream or (player and frame)):
            LOG.warning('ВК Видео: готовность ID %d не подтверждена (processing=%s, converting=%s, duration=%s, frame=%s); стена ждёт',
                        vid, bool(video.get('processing')), bool(video.get('converting')), duration if isinstance(duration, (int, float)) else 0, frame)
            raise VKVideoNotReady('ВК Видео: обработка не подтверждена; повтор проверки без загрузки')
        LOG.info('ВК Видео: API подтвердил признаки готовности, ID %d, длительность %s с', vid, duration)

    def check_upload_status(self, status: int) -> None:
        # 5xx от отдельного CDN историй не означает сбой авторизации VK.
        # Ограничения/отказ доступа по-прежнему действуют глобально.
        if status in (401, 403, 429) or 300 <= status < 400:
            vk_check_http(status, 'загрузка истории')

    def post(self, text: str, attachments: list[str], guid: str) -> int:
        params = dict(owner_id=-VK_GROUP_ID, from_group=1, message=text,
                      attachments=','.join(attachments), guid=guid)
        # Multiple photos in ONE wall post, shown as a swipable carousel where
        # the VK client supports the primary_attachments_mode parameter.
        if VK_CAROUSEL and len(attachments) > 1 and all(a.startswith('photo') for a in attachments):
            params['primary_attachments_mode'] = 'carousel'
        response = self.method('wall.post', user=False, **params)
        if not isinstance(response, dict) or 'post_id' not in response:
            raise RuntimeError('VK wall.post вернул неожиданный результат')
        return int(response['post_id'])

    def comment(self, post_id: int, guid: str) -> int:
        """Create first comment strictly on behalf of the managed community."""
        response = self.method('wall.createComment', user=False,
                               owner_id=-VK_GROUP_ID, post_id=int(post_id),
                               from_group=VK_GROUP_ID, message=comment_text(), guid=guid)
        if not isinstance(response, dict) or 'comment_id' not in response:
            raise RuntimeError('VK wall.createComment вернул неожиданный результат')
        return int(response['comment_id'])



def _saved_photo_cache_key(telegram_message_id: int) -> str:
    # ID Telegram уникален только в пределах канала, учитываем источник и группу.
    return f'{VK_GROUP_ID}:{SOURCE}:{int(telegram_message_id)}'


def _saved_photo_cache_read() -> dict:
    try:
        entries = json.loads(VK_SAVED_PHOTO_CACHE.read_text(encoding='utf-8'))
        if isinstance(entries, dict) and entries.get('version') == 1:
            items = entries.get('items', {})
            if isinstance(items, dict):
                return items
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError):
        LOG.warning('ВК: не удалось прочитать журнал ранее сохранённых фотографий; '
                    'буду загружать их повторно')
    return {}


def _saved_photo_cache_write(entries: dict) -> None:
    # Ограничиваем размер журнала, включая альбомы, не дошедшие до wall.post.
    if len(entries) > 500:
        entries = dict(sorted(entries.items(), key=lambda x: float(x[1].get('saved_at', 0))
                              if isinstance(x[1], dict) else 0, reverse=True)[:500])
    tmp = VK_SAVED_PHOTO_CACHE.with_suffix('.tmp')
    tmp.write_text(json.dumps({'version': 1, 'items': entries}, ensure_ascii=False),
                   encoding='utf-8')
    tmp.replace(VK_SAVED_PHOTO_CACHE)


def _saved_photo_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def saved_photo_get(message_id: int, path: Path) -> str | None:
    item = _saved_photo_cache_read().get(_saved_photo_cache_key(message_id))
    if not isinstance(item, dict):
        return None
    attachment = item.get('attachment', '')
    if not isinstance(attachment, str) or not re.fullmatch(
            r'(?:photo|video)-?\d+_\d+(?:_[A-Za-z0-9]+)?', attachment):
        return None
    if item.get('digest') != _saved_photo_digest(path):
        return None
    return attachment


def saved_photo_put(message_id: int, path: Path, attachment: str) -> None:
    if not re.fullmatch(r'(?:photo|video)-?\d+_\d+(?:_[A-Za-z0-9]+)?', attachment):
        raise ValueError('Невозможно сохранить некорректную ссылку на вложение ВК')
    entries = _saved_photo_cache_read()
    entries[_saved_photo_cache_key(message_id)] = {
        'attachment': attachment,
        'digest': _saved_photo_digest(path),
        'saved_at': time.time(),
    }
    _saved_photo_cache_write(entries)


def saved_photo_forget_batch(batch: list) -> None:
    entries = _saved_photo_cache_read()
    removed = False
    for message in batch:
        key = _saved_photo_cache_key(message.id)
        if key in entries:
            del entries[key]
            removed = True
    if removed:
        _saved_photo_cache_write(entries)


def max_state_read() -> dict:
    if not MAX_STATE.exists():
        return {}
    value = json.loads(MAX_STATE.read_text(encoding='utf-8'))
    if not isinstance(value, dict) or 'last_id' not in value:
        raise ValueError('Некорректный журнал MAX')
    last = int(value['last_id'])
    pending = value.get('pending')
    if pending is not None and (not isinstance(pending, dict) or
            pending.get('kind') not in ('uncertain', 'invalid') or
            not last < int(pending['first_id']) <= int(pending['last_id'])):
        raise ValueError('Некорректная незавершённая публикация MAX')
    return value


def read_max_last_id() -> int | None:
    value = max_state_read()
    return int(value['last_id']) if value else None


def save_max_last_id(mid: int, pending: dict | None = None):
    MAX_STATE.parent.mkdir(parents=True, exist_ok=True)
    temp = MAX_STATE.with_suffix('.tmp')
    value = {'last_id': int(mid)}
    if pending is not None:
        value['pending'] = pending
    temp.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
    temp.replace(MAX_STATE)


def reserve_max(batch, kind: str):
    progress = max_state_read()
    if progress.get('pending'):
        raise RuntimeError('MAX: сначала разрешите незавершённую отправку')
    last = int(progress.get('last_id', int(batch[0].id) - 1))
    save_max_last_id(last, {'first_id': int(batch[0].id), 'last_id': int(batch[-1].id), 'kind': kind})


def resolve_max_pending(action: str, mid: int):
    progress = max_state_read()
    pending = progress.get('pending')
    if not pending or pending['last_id'] != mid:
        LOG.warning('MAX: действие не применено, нет ожидающей записи с ID %d', mid)
        return False
    if action == 'confirm' and pending['kind'] == 'uncertain':
        save_max_last_id(mid)
    elif action == 'skip' and pending['kind'] == 'invalid':
        save_max_last_id(mid)
    elif action == 'retry':
        save_max_last_id(int(progress['last_id']))
    else:
        raise ValueError('MAX: действие не соответствует состоянию отправки')
    MAX_BACKOFF_STATE.unlink(missing_ok=True)
    LOG.warning('MAX: ручное действие %s для Telegram ID %d', action, mid)
    return True


def max_backoff_remaining():
    if not MAX_BACKOFF_STATE.exists():
        return False
    return time.time() < float(json.loads(MAX_BACKOFF_STATE.read_text())['until'])


def max_backoff_start():
    tmp = MAX_BACKOFF_STATE.with_suffix('.tmp')
    tmp.write_text(json.dumps({'until': time.time() + MAX_BACKOFF_SECONDS}))
    tmp.replace(MAX_BACKOFF_STATE)


async def stream_batches(messages):
    """One album at a time; don't retain the entire Telegram history in RAM."""
    batch = []
    async for msg in messages:
        if batch and not (msg.grouped_id and msg.grouped_id == batch[0].grouped_id):
            yield batch
            batch = []
        batch.append(msg)
    if batch:
        yield batch


def batches(messages: list) -> list[list]:
    """Merge consecutive messages with identical Telegram grouped_id."""
    result = []
    for message in messages:
        if result and message.grouped_id and result[-1][0].grouped_id == message.grouped_id:
            result[-1].append(message)
        else:
            result.append([message])
    return result


def media_messages(batch):
    return [m for m in batch if m.media and not isinstance(m.media, types.MessageMediaWebPage)]


def skipped_batch_reason(batch: list) -> str | None:
    """Skip unsupported media, and bot service/command messages in protected mode.

    Link previews do not count as attachments, so regular text/link posts stay.
    Detection uses Telegram metadata only: no file download or VK API request.
    """
    if PROTECTED_MODE:
        # В диалоге с ботом передаём лишь собственные сообщения владельца.
        if any(not getattr(message, 'out', False) for message in batch):
            return 'входящее сообщение бота'
        # /start и другие команды боту не превращаем в записи ВК/MAX.
        if any(not m.media and (m.raw_text or '').lstrip().startswith('/') for m in batch):
            return 'команда боту'
    media = media_messages(batch)
    if any(not is_photo(m) and media_type(m) != 'video' for m in media):
        return 'неподдерживаемое вложение'
    if len(media) > 10:
        return 'больше 10 вложений в альбоме'
    return None


async def download_once(tg: TelegramClient, batch: list, directory: Path) -> dict[int, Path]:
    """Download once and prepare one shared image for VK, MAX, and VK Stories."""
    files = {}
    for msg in media_messages(batch):
        # Unique directory: identical original filenames in one album cannot overwrite each other.
        target = directory / str(msg.id)
        target.mkdir(parents=True, exist_ok=True)
        size = getattr(getattr(msg, 'file', None), 'size', None)
        if isinstance(size, int) and size > max(0, shutil.disk_usage(directory).free - 32 * 1024 * 1024):
            raise RuntimeError('Недостаточно места для вложения Telegram; очередь сохранена')
        path = await tg.download_media(msg, file=str(target))
        if not isinstance(path, str) or not path:
            raise RuntimeError(f'Telegram не сохранил файл для сообщения {msg.id}')
        original = Path(path)
        if media_type(msg) == 'video' and original.suffix.lower() not in VIDEO_SUFFIXES:
            ext = VIDEO_MIME_SUFFIX.get((getattr(msg.file, 'mime_type', '') or '').lower())
            if ext:
                new_path = original.with_suffix(ext)
                original.rename(new_path)
                original = new_path
        if media_type(msg) == 'video':
            if isinstance(size, int) and size > 0 and original.stat().st_size != size:
                raise video_media.VideoValidationError('Видео: размер скачанного файла не совпадает с Telegram')
            await asyncio.to_thread(video_media.prepare, original)
        if is_photo(msg) and image_branding.enabled():
            files[msg.id] = await asyncio.to_thread(
                image_branding.brand_image, original, directory / 'branded' / f'{msg.id}.jpg')
            LOG.info('Логотип: подготовлено фото Telegram ID %d', msg.id)
        else:
            files[msg.id] = original
        LOG.info('Скачано из Telegram: %s', files[msg.id].name)
    return files


async def check_vk_video_ready(vk, attachment):
    try:
        await asyncio.to_thread(vk.ensure_video_ready, attachment)
    except VKVideoNotReady:
        vk_photo_backoff_start('ожидаю обработки видео', seconds=60)
        raise


async def publish_vk(vk: VK, batch: list, files: dict[int, Path], previous_last_id: int):
    """Preserve VK logic, including resumed first comment and swipable photo album."""
    text = '\n\n'.join(filter(None, (telegram_text(m) for m in batch if m.raw_text)))
    media = media_messages(batch)
    if len(media) > 10 or any(not is_photo(m) and media_type(m) != 'video' for m in media):
        raise ValueError('ВК: неподдерживаемый состав публикации')
    attachments = []
    for index, message in enumerate(media, start=1):
        filepath = files[message.id]
        kind = 'photo' if is_photo(message) else 'video'
        previous = await asyncio.to_thread(saved_photo_get, message.id, filepath)
        if previous and previous.startswith(kind):
            if kind == 'video' and VK_VIDEO_REQUIRE_SUBSCRIBERS:
                try:
                    previous = await asyncio.to_thread(vk.ensure_video_members, previous, *vk_video_metadata(text))
                except Exception as exc:
                    if not vk_auth_backoff_remaining():
                        vk_photo_backoff_start('проверка приватности видео не завершена'
                                               if isinstance(exc, VKVideoPrivacyError) else 'проверка видео не завершена')
                    raise
            if kind == 'video':
                await check_vk_video_ready(vk, previous)
            LOG.info('ВК: вложение %d/%d Telegram ID %d уже загружено', index, len(media), message.id)
            attachments.append(previous)
            continue
        LOG.info('ВК: загружаю %s %d/%d (Telegram ID %d)', kind, index, len(media), message.id)
        try:
            if kind == 'video':
                video_title, video_description = vk_video_metadata(text)
                attachment = await asyncio.to_thread(
                    vk.upload_video, filepath, video_title, video_description,
                    **({'message_id': message.id} if VK_VIDEO_REQUIRE_SUBSCRIBERS else {}))
            else:
                attachment = await asyncio.to_thread(vk.upload_photo, filepath)
        except Exception as exc:
            if kind == 'video' and not vk_auth_backoff_remaining():
                vk_photo_backoff_start('проверка приватности видео не завершена'
                                       if isinstance(exc, VKVideoPrivacyError) else 'загрузка или проверка видео не завершена')
            LOG.warning('ВК: обработка %s Telegram ID %d не завершена', kind, message.id)
            raise
        await asyncio.to_thread(saved_photo_put, message.id, filepath, attachment)
        if kind == 'video':
            video_pending_path(message.id).unlink(missing_ok=True)
            await check_vk_video_ready(vk, attachment)
        attachments.append(attachment)
    if not text.strip() and not attachments:
        checkpoint_save(batch[-1].id)
        return attachments
    guid = f'tg_{VK_GROUP_ID}_{batch[0].id}_{batch[-1].id}'
    post_id = await asyncio.to_thread(vk.post, text, attachments, guid)
    # Сохраняем адрес поста ДО комментария — для надёжной доставки анонса
    # в VK Канал при сбое комментариев, MAX или перезапуске Worker.
    wall_post_links_save(batch[-1].id, post_id, next((a for a in attachments if a.startswith('photo')), ''))
    await asyncio.to_thread(saved_photo_forget_batch, batch)
    # Сразу сохраняем ID готового поста, чтобы не дублировать запись,
    # если создание комментария временно не сработает.
    if COMMENT_ON_POST and comment_text():
        comment_guid = f'tg_comment_{VK_GROUP_ID}_{post_id}'
        checkpoint_save(previous_last_id, {
            'post_id': post_id, 'last_id': batch[-1].id,
            'comment_guid': comment_guid,
        })
        LOG.info('ВК: запись создана https://vk.ru/wall-%s_%s; комментирую от группы',
                 VK_GROUP_ID, post_id)
        await asyncio.to_thread(vk.comment, post_id, comment_guid)
    checkpoint_save(batch[-1].id)
    LOG.info('ВК: готово, %d вложений; https://vk.ru/wall-%s_%s',
             len(attachments), VK_GROUP_ID, post_id)
    return attachments


async def publish_vk_story(vk: VK, batch: list, files: dict[int, Path]):
    """После wall.post публикует историю с графической карточкой V13.

    Отсутствие фото означает пропуск (без блокировки остальных площадок).
    Перед stories.save фиксируем pending: если ответ сети потерялся, бот НЕ
    отправит дубликат. Проверка делается вручную по инструкции.
    """
    last = int(batch[-1].id)
    progress = story_checkpoint_read()
    if progress.get('pending'):
        raise RuntimeError('Есть незавершённая отправка истории; см. --status')
    published = wall_post_for_batch(batch)
    if published and not published.get('first_photo'):
        # Текстовые посты сохраняются в группе, но история V13 без фото не нужна.
        story_checkpoint_save(last)
        LOG.info('VK История: Telegram ID %d пропущен (в записи нет фото)', last)
        return
    if not published and all(not (m.raw_text or m.media) for m in batch):
        # Пустые сообщения не создают wall.post: нечего репостить.
        story_checkpoint_save(last)
        return
    if not published or not published.get('post_id'):
        raise RuntimeError('Нет подтверждённой записи стены ВК для истории: Telegram ID '+str(last))
    post_id = int(published['post_id'])

    def before_save():
        # Вызывается ПОСЛЕ успешной загрузки JPG, непосредственно перед stories.save.
        # Резервируем отправку ДО сетевого запроса, чтобы избежать дубликатов.
        story_checkpoint_save(int(progress['last_id']),
                              {'telegram_id': last, 'post_id': post_id})

    # Используем Telegram-оригиналы из текущего временного каталога.
    # Это устраняет повторные обращения к фото-CDN ВК (HTTP 429/500).
    story_media = [m for m in media_messages(batch) if is_photo(m)][:5]
    story_paths = [files[m.id] for m in story_media]
    story_text = '\n\n'.join(filter(None, (telegram_text(m) for m in batch if m.raw_text)))
    LOG.info('VK История: собираю коллаж из Telegram (%d фото), VK post %d',
             len(story_paths), post_id)
    result = await asyncio.to_thread(vk_story_cards.publish_wall_story,
                                     vk, VK_GROUP_ID, post_id,
                                     before_save=before_save,
                                     source_paths=story_paths, source_text=story_text)
    story_checkpoint_save(last)
    LOG.info('VK История: опубликован Telegram ID %d → https://vk.ru/wall-%d_%d; ответ=%s',
             last, VK_GROUP_ID, post_id, type(result).__name__)


async def publish_vk_channel(vk: VK, batch: list, files: dict[int, Path]):
    """Анонс ВК-канала ведёт на УЖЕ созданную запись сообщества.

    Для канала прикрепляем не более ОДНОЙ фотографии. Проверка
    сопоставления с wall post обязательна: ссылку не выдумываем.
    """
    published = wall_post_for_batch(batch)
    if not published or not published.get('post_id'):
        raise RuntimeError(
            'VK Канал ждёт публикации на стене ВК: ' + str(batch[-1].id)
            + '; канал не будет ссылаться на несуществующую запись')
    photos = [msg for msg in media_messages(batch) if is_photo(msg)]
    photo = str(published.get('first_photo') or '')
    if photos and not photo:
        # Fallback when the VK post info was imported without an attachment.
        photo = await asyncio.to_thread(vk.upload_photo, files[photos[0].id])
    attachments = [photo] if photo else []
    text = teaser_from_batch(batch, int(published['post_id']))
    stable = f'vkchannel:teaser:{VK_CHANNEL_ID}:{batch[0].id}:{batch[-1].id}'
    guid = str(uuid.uuid5(uuid.NAMESPACE_URL, stable))
    response = await asyncio.to_thread(vk.channel_post, text, attachments, guid)
    save_channel_last_id(batch[-1].id)
    LOG.info('VK Канал: анонс Telegram ID %d–%d (%d фото) → https://vk.ru/wall-%d_%d; ответ=%s',
             batch[0].id, batch[-1].id, len(attachments), VK_GROUP_ID,
             int(published['post_id']), type(response).__name__)


def max_media_cached(key):
    try:
        entry = json.loads(MAX_MEDIA_CACHE.read_text(encoding='utf-8'))
        if entry.get('key') == key and 0 <= time.time() - float(entry['created']) < 1800:
            attachments = entry.get('attachments')
            if isinstance(attachments, list) and all(isinstance(a, dict) and isinstance(a.get('payload'), dict) and isinstance(a['payload'].get('token'), str) and a['payload']['token'] for a in attachments):
                return attachments
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        pass
    return None


def max_media_save(key, attachments):
    # Attachment tokens are secrets. Atomic private file, one pending batch only.
    fd, filename = tempfile.mkstemp(prefix='.max-media-', dir=MAX_MEDIA_CACHE.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as file:
            json.dump({'key': key, 'created': time.time(), 'attachments': attachments}, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(filename, MAX_MEDIA_CACHE)
    finally:
        Path(filename).unlink(missing_ok=True)


async def publish_max(max_client: MaxClient, batch: list, files: dict[int, Path]):
    """Preserve MAX HTML entities and upload protocol."""
    text = '\n\n'.join(filter(None, (telegram_html(m) for m in batch if m.raw_text)))
    if len(text) > 4000:
        raise MaxValidationError('MAX: текст длиннее 4000 символов')
    media = [(m, media_type(m)) for m in media_messages(batch)]
    if any(kind is None for _, kind in media):
        raise MaxValidationError('MAX: неподдерживаемый тип вложения')
    if len(media) > 12 or (any(kind in {'audio', 'file'} for _, kind in media) and len(media) > 1):
        raise MaxValidationError('MAX: неподдерживаемое сочетание или количество вложений')
    for msg, kind in media:
        if kind == 'video':
            path = video_media.upload_path(files[msg.id])
            if path.suffix.lower() not in VIDEO_SUFFIXES:
                raise MaxValidationError('MAX: расширение видео не поддерживается')
            if path.stat().st_size > MAX_VIDEO_BYTES:
                raise MaxValidationError('MAX: видео превышает лимит 250 МБ; отправь уменьшенный файл')
    key = None
    if any(kind == 'video' for _, kind in media):
        key = [str(getattr(max_client, 'chat_id', '')),
               hashlib.sha256(str(getattr(max_client, 'token', '')).encode()).hexdigest(),
               [[m.id, kind, await asyncio.to_thread(_saved_photo_digest, files[m.id])] for m, kind in media]]
    attachments = max_media_cached(key) if key is not None else None
    if attachments is not None:
        LOG.info('MAX: повторно использую токены вложений Telegram ID %d', batch[-1].id)
    else:
        attachments = []
        for msg, kind in media:
            if kind is None:
                raise MaxValidationError('MAX: неподдерживаемый тип вложения')
            path = video_media.upload_path(files[msg.id]) if kind == 'video' else files[msg.id]
            ext = path.suffix.lower()
            if kind == 'image' and ext not in {
                '.jpg', '.jpeg', '.png', '.gif', '.tif', '.tiff', '.bmp', '.heic'
            }:
                kind = 'file'
            if kind == 'video' and ext not in {'.mp4', '.mov', '.mkv', '.webm'}:
                raise MaxValidationError('MAX: расширение видео не поддерживается')
            attachments.append(await asyncio.to_thread(max_client.upload, path, kind))
        if key is not None:
            max_media_save(key, attachments)
    if len(attachments) > 1 and any(a['type'] == 'file' for a in attachments):
        raise MaxValidationError('MAX: нельзя объединять документ и фото')
    if attachments:
        await asyncio.sleep(2)
    if not text and not attachments:
        save_max_last_id(batch[-1].id)
        return
    reserve_max(batch, 'uncertain')
    try:
        await asyncio.to_thread(max_client.send, text, attachments)
    except MaxRejected as exc:
        # Only a confirmed rejection permits an automatic retry.
        save_max_last_id(int(max_state_read()['last_id']))
        if isinstance(exc, MaxNotReady):
            LOG.warning('MAX: attachment.not.ready; проверю позднее без повторной загрузки')
        elif key is not None:
            MAX_MEDIA_CACHE.unlink(missing_ok=True)
        raise
    save_max_last_id(batch[-1].id)
    if key is not None:
        MAX_MEDIA_CACHE.unlink(missing_ok=True)
    LOG.info('MAX: готово, Telegram ID %d–%d (%d вложений)',
             batch[0].id, batch[-1].id, len(attachments))


async def recover_vk_comment(vk: VK) -> bool:
    """Retry ONLY missing comment after a post already exists."""
    pending = checkpoint_read().get('pending_comment')
    if not pending:
        return True
    pid = int(pending['post_id'])
    try:
        await asyncio.to_thread(vk.comment, pid, pending['comment_guid'])
    except Exception as exc:
        vk_auth_backoff_on_error(exc)
        LOG.error('ВК: пост %s уже есть, комментарий не добавлен (%s); повторю позже', pid, type(exc).__name__)
        return False
    checkpoint_save(int(pending['last_id']))
    LOG.info('ВК: восстановлен комментарий к https://vk.ru/wall-%s_%s', VK_GROUP_ID, pid)
    return True


async def process_scan(tg, source, vk: VK, max_client: MaxClient,
                       vk_last: int, max_last: int,
                       channel_last: int | None = None,
                       story_last: int | None = None) -> tuple[int, int, int | None, int | None]:
    """Independent progress and errors for VK group, MAX, VK Channel and VK Stories."""
    auth_blocked = vk_auth_backoff_remaining() > 0
    vk_blocked = auth_blocked or not await recover_vk_comment(vk)
    if vk_photo_backoff_remaining() > 0:
        vk_blocked = True
    if not vk_blocked:
        restored_vk_last = checkpoint_load()
        if restored_vk_last is not None:
            vk_last = restored_vk_last
    max_progress = max_state_read()
    max_last = int(max_progress.get('last_id', max_last))
    max_pending = max_progress.get('pending')
    max_blocked = bool(max_pending) or max_backoff_remaining()
    channel_blocked = auth_blocked or bool(vk_auth_backoff_remaining())
    story_blocked = bool(VK_STORY_ENABLED and
                          (channel_blocked or story_checkpoint_read().get('pending')
                           or story_backoff_remaining() > 0))
    lower_bounds = []
    if not vk_blocked: lower_bounds.append(vk_last)
    if not max_blocked: lower_bounds.append(max_last)
    if VK_CHANNEL_ENABLED and channel_last is not None and not channel_blocked:
        lower_bounds.append(channel_last)
    if VK_STORY_ENABLED and story_last is not None and not story_blocked:
        lower_bounds.append(story_last)
    if not lower_bounds:
        return vk_last, max_last, channel_last, story_last
    bottom = min(lower_bounds)
    async for batch in stream_batches(tg.iter_messages(source, min_id=bottom, reverse=True)):
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=ALBUM_DELAY_SECONDS)
        if any(m.date > cutoff for m in batch):
            break
        last = int(batch[-1].id)
        if vk_auth_backoff_remaining():
            vk_blocked = channel_blocked = story_blocked = True
        send_vk = not vk_blocked and last > vk_last
        send_max = not max_blocked and last > max_last
        send_channel = (VK_CHANNEL_ENABLED and channel_last is not None
                        and not channel_blocked and last > channel_last)
        send_story = (VK_STORY_ENABLED and story_last is not None
                      and not story_blocked and last > story_last)
        # Only unsupported attachments or service messages are skipped.
        # Photos and videos, including mixed albums, proceed to all main platforms.
        skip_reason = skipped_batch_reason(batch)
        if skip_reason is None and not media_messages(batch) and not any(telegram_text(m) for m in batch):
            skip_reason = 'после удаления ссылок нет текста и вложений'
        if skip_reason is not None:
            if send_vk:
                checkpoint_save(last)
                vk_last = last
            if send_max:
                save_max_last_id(last)
                max_last = last
            if send_channel:
                save_channel_last_id(last)
                channel_last = last
            if send_story:
                story_checkpoint_save(last)
                story_last = last
            if send_vk or send_max or send_channel or send_story:
                LOG.info('Telegram ID %d–%d: пропускаю целиком (%s); '
                         'ВК, MAX, Канал, Истории — без публикации',
                         batch[0].id, last, skip_reason)
            continue

        # Пока запись VK не существует, VK Канал и Истории не имеют назначения.
        # Не нужно повторно скачивать вложения из Telegram при задержке стены.
        if not send_vk and not wall_post_for_batch(batch):
            if send_channel:
                channel_blocked = True
                send_channel = False
            if send_story:
                story_blocked = True
                send_story = False
        if not send_vk and not send_max and not send_channel and not send_story:
            if vk_blocked and max_blocked and (channel_blocked or not VK_CHANNEL_ENABLED) and (story_blocked or not VK_STORY_ENABLED):
                break
            continue
        with tempfile.TemporaryDirectory(prefix='tg_vk_max_') as dirname:
            try:
                # Даже при восстановлении только VK Истории берём первые
                # 5 фото напрямую из Telegram. CDN ВК иногда отдаёт 429/500.
                # For VK/MAX, download all photos/videos; channel and story only use photos.
                required_batch = (batch if send_max or send_vk else
                                  [m for m in batch if is_photo(m)])
                if send_story and not (send_vk or send_max or send_channel):
                    required_batch = required_batch[:5]
                files = (await download_once(tg, required_batch, Path(dirname))
                         if required_batch else {})
            except Exception as exc:
                LOG.error('Telegram: не удалось подготовить файлы для ID %s (%s)', last, str(exc) if isinstance(exc, video_media.VideoValidationError) else type(exc).__name__)
                if send_vk: vk_blocked = True
                if send_max: max_blocked = True
                if send_channel: channel_blocked = True
                if send_story: story_blocked = True
                if (vk_blocked and max_blocked and
                        (channel_blocked or not VK_CHANNEL_ENABLED) and
                        (story_blocked or not VK_STORY_ENABLED)):
                    break
                continue
            jobs, names = [], []
            if send_vk:
                names.append('ВКонтакте')
                jobs.append(publish_vk(vk, batch, files, vk_last))
            if send_max:
                names.append('MAX')
                jobs.append(publish_max(max_client, batch, files))
            results = await asyncio.gather(*jobs, return_exceptions=True)
            for name, result in zip(names, results):
                if isinstance(result, BaseException):
                    LOG.error('%s: ошибка на Telegram ID %d (%s)', name, last, type(result).__name__)
                    if name == 'ВКонтакте':
                        vk_blocked = True
                        vk_auth_backoff_on_error(result)
                    else:
                        max_blocked = True
                        if isinstance(result, MaxValidationError):
                            LOG.error('MAX: %s', str(result))
                            reserve_max(batch, 'invalid')
                        pending = max_state_read().get('pending')
                        if pending:
                            LOG.error('MAX: очередь остановлена, ID %d, состояние %s; см. --status',
                                      pending['last_id'], pending['kind'])
                        else:
                            max_backoff_start()
                elif name == 'ВКонтакте':
                    vk_last = last
                else:
                    max_last = last
            # Анонс только ПОСЛЕ успешного wall.post. Если группа недоступна,
            # канал подождёт; MAX продолжит работу независимо.
            if send_channel and (vk_auth_backoff_remaining() or not wall_post_for_batch(batch)):
                channel_blocked = True
            elif send_channel:
                try:
                    await publish_vk_channel(vk, batch, files)
                except Exception as exc:
                    vk_auth_backoff_on_error(exc)
                    LOG.error('VK Канал: ошибка на Telegram ID %d (%s); попробую позже', last, type(exc).__name__)
                    channel_blocked = True
                else:
                    channel_last = last
            # История публикуется ТОЛЬКО после реального wall.post, отдельно от
            # MAX/Канала. Сбои историй не заставляют повторять пост в группе.
            if send_story and (vk_auth_backoff_remaining() or not wall_post_for_batch(batch)):
                story_blocked = True
            elif send_story:
                try:
                    await publish_vk_story(vk, batch, files)
                except Exception as exc:
                    vk_auth_backoff_on_error(exc)
                    # Не логируем полный traceback: в API URL могли быть токены.
                    # Для NameError показываем лишь безопасное имя переменной.
                    missing_name = getattr(exc, 'name', '') if isinstance(exc, NameError) else ''
                    safe_name = re.sub(r'[^A-Za-z0-9_]', '', str(missing_name or ''))[:70]
                    detail = f", не определено имя {safe_name}" if safe_name else ''
                    if isinstance(exc, vk_story_cards.StoryPublishError):
                        # Только собственные диагностические тексты, без утечек URL/токенов.
                        detail = ': ' + str(exc)
                    LOG.error('VK История: ошибка Telegram ID %d (%s%s); %s',
                              last, type(exc).__name__, detail,
                              ('публикация может быть завершена; проверь --status'
                               if story_checkpoint_read().get('pending')
                               else 'попробую позднее'))
                    story_blocked = True
                    if not story_checkpoint_read().get('pending'):
                        story_backoff_start()
                else:
                    story_last = last
                    story_backoff_clear()
        if (vk_blocked and max_blocked and
                (channel_blocked or not VK_CHANNEL_ENABLED) and
                (story_blocked or not VK_STORY_ENABLED)):
            break
        await asyncio.sleep(0.7)
    return vk_last, max_last, channel_last, story_last


def protected_bot_identity() -> tuple[int, str]:
    """Get source bot from Bot API; never log secrets (including token URLs)."""
    token = required('TG_BOT_TOKEN')
    required('TG_OWNER_ID')
    required('TG_PUBLIC_CHANNEL')
    if not os.getenv('TG_OWNER_ID', '').strip().isdecimal():
        raise ValueError('TG_OWNER_ID: нужен числовой Telegram ID владельца')
    try:
        response = requests.get('https://api.telegram.org/bot' + token + '/getMe',
                                timeout=(15, 30))
        info = response.json()
    except (requests.RequestException, ValueError):
        # Токен включён в URL, нельзя логировать exception или response body.
        raise RuntimeError('Telegram Bot API getMe: ошибка соединения или ответа') from None
    if not isinstance(info, dict) or info.get('ok') is not True:
        raise RuntimeError('Telegram Bot API getMe: бот не авторизован (проверь TG_BOT_TOKEN)')
    details = info.get('result') or {}
    bot_id = details.get('id')
    username = details.get('username')
    if not isinstance(bot_id, int) or not isinstance(username, str) or not username:
        raise RuntimeError('Telegram Bot API getMe: не удалось определить имя бота')
    return bot_id, '@' + username


def protected_check_source(bot_id: int, owner_id: int):
    """Avoid mixing saved Telegram message IDs from different bot dialogs."""
    filename = DATA_DIR / 'protected_source.json'
    current = {'bot_id': bot_id, 'owner_id': owner_id}
    if filename.exists():
        try:
            old = json.loads(filename.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            raise RuntimeError('Файл protected_source.json повреждён; исправь вручную, не удаляй журналы') from None
        if old != current:
            raise RuntimeError('Сменился Telegram-бот или владелец. Старые журналы /data/protected_pipeline '
                               'нельзя повторно использовать без переноса; публикации остановлены')
    else:
        tmp = filename.with_suffix('.tmp')
        tmp.write_text(json.dumps(current), encoding='utf-8')
        tmp.replace(filename)


async def autopost(once: bool = False):
    vk = VK()
    max_client = MaxClient(required('MAX_TOKEN'), int(required('MAX_CHAT_ID')))
    api_id = int(required('TG_API_ID'))
    api_hash = required('TG_API_HASH')
    if not SOURCE and not PROTECTED_MODE:
        raise ValueError('Не заполнен TG_CHANNEL')

    manual_action = os.getenv('VK_STORY_PENDING_ACTION', '').strip().lower()
    if manual_action in ('confirm', 'retry'):
        resolve_story_pending(manual_action)
    elif manual_action:
        raise ValueError('VK_STORY_PENDING_ACTION: допустимы только confirm или retry')

    max_action = os.getenv('MAX_PENDING_ACTION', '').strip().lower()
    if max_action:
        action, sep, mid = max_action.partition(':')
        if not sep or action not in ('confirm', 'retry', 'skip') or not mid.isdecimal():
            raise ValueError('MAX_PENDING_ACTION: нужен confirm:ID, retry:ID или skip:ID')
        resolve_max_pending(action, int(mid))

    session_string = os.getenv('TG_SESSION_STRING', '').strip()
    session = StringSession(session_string) if session_string else LOCAL_SESSION
    async with TelegramClient(session, api_id, api_hash) as tg:
        if PROTECTED_MODE:
            # Указываем бота автоматически: TG_CHANNEL может всё ещё содержать
            # старый @your_channel и не должен приводить к чтению защищённых постов.
            bot_id, bot_username = await asyncio.to_thread(protected_bot_identity)
            owner_id = int(required('TG_OWNER_ID'))
            me = await tg.get_me()
            if not me or me.id != owner_id or getattr(me, 'bot', False):
                raise RuntimeError('TG_SESSION_STRING не принадлежит TG_OWNER_ID; '
                                   'проверь Telegram-аккаунт перед запуском')
            source = await tg.get_entity(bot_username)
            if source.id != bot_id or not getattr(source, 'bot', False):
                raise RuntimeError('Не удалось подтвердить приватный диалог с TG_BOT_TOKEN')
            protected_check_source(bot_id, owner_id)
            LOG.info('Защищённый режим: читаю личный диалог с %s; '
                     'оригиналы публикует Bot API; журналы: %s', bot_username, DATA_DIR)
        else:
            source = await tg.get_entity(SOURCE)
        vk_last = checkpoint_load()
        max_last = read_max_last_id()
        channel_last = read_channel_last_id() if VK_CHANNEL_ENABLED else None
        story_last = story_checkpoint_load() if VK_STORY_ENABLED else None
        if vk_last is None or max_last is None:
            latest = await tg.get_messages(source, limit=1)
            newest = latest[0].id if latest else 0
            if vk_last is None:
                vk_last = int(os.getenv('VK_INITIAL_LAST_ID') or newest)
                checkpoint_save(vk_last)
                LOG.warning('ВК: журнал не найден. Начинаю после Telegram ID %d', vk_last)
            if max_last is None:
                max_last = int(os.getenv('MAX_INITIAL_LAST_ID') or newest)
                save_max_last_id(max_last)
                LOG.warning('MAX: журнал не найден. Начинаю после Telegram ID %d', max_last)

        if VK_CHANNEL_ENABLED and channel_last is None:
            # Safety: do not dump channel's whole Telegram history on enabling.
            latest = await tg.get_messages(source, limit=1)
            newest = latest[0].id if latest else 0
            channel_last = int(os.getenv('VK_CHANNEL_INITIAL_LAST_ID') or newest)
            save_channel_last_id(channel_last)
            LOG.warning('VK Канал: новый журнал создан, старт после Telegram ID %d', channel_last)
        if VK_STORY_ENABLED and story_last is None:
            # Не публикуем истории ко всем предыдущим записям при первом включении.
            story_last = int(os.getenv('VK_STORY_INITIAL_LAST_ID') or vk_last)
            story_checkpoint_save(story_last)
            LOG.warning('VK Истории: новый журнал, начинаю после Telegram ID %d', story_last)
        if VK_STORY_ENABLED and story_checkpoint_read().get('pending'):
            LOG.error('VK Истории: отправка не подтверждена; проверьте истории ВК '
                      'и используйте --story-confirm или --story-retry '
                      '(либо VK_STORY_PENDING_ACTION в Deplexo). Остальные площадки работают.')
        LOG.info('Единый Telegram → VK club%s + MAX chat %s; старт ВК=%d, MAX=%d',
                 VK_GROUP_ID, max_client.chat_id, vk_last, max_last)
        LOG.info('VK Канал: %s, channel_id=%d', 'включен' if VK_CHANNEL_ENABLED else 'выключен', VK_CHANNEL_ID)
        LOG.info('VK Истории: %s', 'включены' if VK_STORY_ENABLED else 'выключены')
        if VK_STORY_ENABLED and story_backoff_remaining():
            LOG.warning('VK Истории: предыдущая ошибка; до повторной попытки около %d минут',
                        (story_backoff_remaining()+59)//60)
        if PROTECTED_MODE and not once:
            # Запуск только ПОСЛЕ подготовки сессии и checkpoint-файлов.
            # Второй Worker / отдельный start_protected.py не требуется.
            from tg_protected_bridge import start_background
            start_background()
        x_task = None
        if os.getenv('X_ENABLED', '0').strip() == '1':
            x_task = asyncio.create_task(x_autopost.run(tg, source, sys.modules[__name__], once=once))
        else:
            LOG.info('X: выключен (X_ENABLED=0)')
        try:
            while True:
                try:
                    vk_last, max_last, channel_last, story_last = await process_scan(
                        tg, source, vk, max_client, vk_last, max_last, channel_last, story_last)
                except Exception as exc:
                    LOG.error('Ошибка прохода очереди (%s), повторю запрос', type(exc).__name__)
                    # A partially completed scan may already have advanced journals.
                    vk_last = checkpoint_load() if checkpoint_load() is not None else vk_last
                    max_last = read_max_last_id() if read_max_last_id() is not None else max_last
                    if VK_CHANNEL_ENABLED: channel_last = read_channel_last_id()
                    if VK_STORY_ENABLED: story_last = story_checkpoint_load()
                if once:
                    break
                await asyncio.sleep(POLL_SECONDS)
            if once and x_task is not None:
                await x_task
        finally:
            if x_task is not None:
                x_task.cancel()
                await asyncio.gather(x_task, return_exceptions=True)


def show_status():
    print('X_ENABLED:', os.getenv('X_ENABLED', '0'))
    try:
        print('X checkpoint:', x_autopost.read_json(DATA_DIR / 'last_x_id.json'))
    except x_autopost.XError as exc:
        print('X checkpoint:', str(exc))
    print('X token cache exists:', (DATA_DIR / 'x_oauth_tokens.json').exists())
    print('VK checkpoint:', CHECKPOINT, checkpoint_read() if CHECKPOINT.exists() else 'не создан')
    print('MAX checkpoint:', MAX_STATE, max_state_read() if MAX_STATE.exists() else 'не создан')
    print('MAX retry cooldown:', max_backoff_remaining())
    if PROTECTED_MODE:
        from tg_protected_bridge import bridge_status
        print('Telegram bridge pending:', bridge_status())
    print('VK Channel checkpoint:', VK_CHANNEL_STATE, read_channel_last_id() if VK_CHANNEL_STATE.exists() else 'не создан')
    print('VK wall post mappings:', VK_WALL_LINKS_STATE, len(wall_post_links_load()))
    print('VK saved photo cache:', VK_SAVED_PHOTO_CACHE, len(_saved_photo_cache_read()))
    print('VK_CHANNEL_ENABLED:', VK_CHANNEL_ENABLED)
    story_progress = story_checkpoint_read()
    print('VK_STORY_ENABLED:', VK_STORY_ENABLED)
    print('VK Story checkpoint:', VK_STORY_STATE, story_progress)
    print('Telegram session file:', LOCAL_SESSION + '.session')
    print('TG_SESSION_STRING установлен:', bool(os.getenv('TG_SESSION_STRING', '').strip()))
    print('Защищённый режим через бота:', PROTECTED_MODE)
    print('Директория журналов:', DATA_DIR)
    print('VK журнал остановки:', VK_AUTH_STATE, VK_AUTH_STATE.exists())
    print('VK cURL-авторизация настроена:', bool(os.getenv('VK_CURL_FILE', '').strip() or os.getenv('VK_CURL_ZB64', '').strip()))


def check_connections():
    """Check non-publishing VK and MAX endpoints; do not log secrets."""
    vk = VK()
    max_client = MaxClient(required('MAX_TOKEN'), int(required('MAX_CHAT_ID')))
    response = max_client.http.get(API + '/me', timeout=(15, 40))
    response.raise_for_status()
    info = response.json()
    print('MAX: авторизация успешна, бот:', info.get('name') or info.get('username') or 'доступен')
    if not (vk.explicit_user_token or vk.web_auth):
        raise RuntimeError('VK: нет пользовательской авторизации для фото')
    vk.method('photos.getWallUploadServer', group_id=VK_GROUP_ID)
    print('ВК: разрешён запрос адреса загрузки фото')
    print('VK Канал: публикация анонсов требует отдельного включения VK_CHANNEL_ENABLED=1')
    print('Проверка выполнена без создания постов/комментариев')


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s: %(message)s')
    LOG.info('Сборка автопостинга: %s', BUILD_ID)
    LOG.info('Логотип на фото: %s', 'включен' if image_branding.enabled() else 'выключен')
    LOG.info('ВК Видео: %s', 'режим members для просмотра и комментариев; проверка до публикации'
             if VK_VIDEO_REQUIRE_SUBSCRIBERS else 'прежний режим; ограничение подписчиков НЕ гарантировано')
    parser = argparse.ArgumentParser(description='Telegram → ВКонтакте и MAX одновременно')
    parser.add_argument('--check', action='store_true', help='Проверка VK и MAX без публикации')
    parser.add_argument('--once', action='store_true', help='Один проход по новым постам и выход')
    parser.add_argument('--status', action='store_true', help='Показать прогресс ВК, MAX, VK Канала без сети')
    parser.add_argument('--test-channel', metavar='TEXT', default=None,
                        help='ОПУБЛИКОВАТЬ один тестовый текст в VK Канал (без MAX/группы)')
    story_actions = parser.add_mutually_exclusive_group()
    story_actions.add_argument('--story-confirm', action='store_true',
                               help='История при неопределённом статусе уже есть в ВК: зачесть без повтора')
    story_actions.add_argument('--story-retry', action='store_true',
                               help='Проверено, что истории нет в ВК: снять блокировку для повторной попытки')
    actions = parser.add_mutually_exclusive_group()
    for action in ('confirm', 'retry', 'skip'):
        actions.add_argument('--max-' + action, type=int, metavar='ID')
    for action in ('confirm', 'retry'):
        actions.add_argument('--bridge-' + action, type=int, metavar='ID')
    args = parser.parse_args()
    if args.status:
        show_status()
    elif args.story_confirm:
        resolve_story_pending('confirm')
    elif args.story_retry:
        resolve_story_pending('retry')
    elif any(getattr(args, 'max_' + a) is not None for a in ('confirm', 'retry', 'skip')):
        for action in ('confirm', 'retry', 'skip'):
            mid = getattr(args, 'max_' + action)
            if mid is not None: resolve_max_pending(action, mid)
    elif args.bridge_confirm is not None or args.bridge_retry is not None:
        from tg_protected_bridge import bridge_resolve
        action = 'confirm' if args.bridge_confirm is not None else 'retry'
        bridge_resolve(action, args.bridge_confirm if action == 'confirm' else args.bridge_retry)
    elif args.check:
        check_connections()
    elif args.test_channel is not None:
        if not args.test_channel.strip():
            parser.error('--test-channel требует непустой текст')
        vk = VK()
        response = vk.channel_post(args.test_channel, [], str(uuid.uuid4()))
        print('VK Канал: тест отправлен. Тип ответа:', type(response).__name__)
    else:
        try:
            asyncio.run(autopost(once=args.once))
        except KeyboardInterrupt:
            LOG.info('Остановлено пользователем')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        LOG.error('Запуск остановлен (%s). Проверьте конфигурацию и журналы.', type(exc).__name__)
        raise SystemExit(1) from None
