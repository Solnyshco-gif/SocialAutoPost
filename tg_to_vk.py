#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Единый автопостер: Telegram -> группа VK, MAX и (опционально) VK Канал.

Один вход в Telegram, одна загрузка каждого вложения из Telegram и независимые
журналы доставки для каждой площадки. VK Канал отправляет только анонс и ссылку
на уже существующую запись на стене сообщества.
VK использует исходный текст, карусель фото и комментарий от группы.
MAX использует исходное Telegram-форматирование HTML.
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

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / '.env')
DATA_DIR = Path(os.getenv('DATA_DIR') or ('/data' if Path('/data').is_dir() else str(ROOT)))
DATA_DIR.mkdir(parents=True, exist_ok=True)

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
LOCAL_SESSION = str(DATA_DIR / 'telegram_account')  # прежняя локальная сессия
POLL_SECONDS = max(5, int(os.getenv('POLL_SECONDS', '15')))
ALBUM_DELAY_SECONDS = max(8, int(os.getenv('ALBUM_DELAY_SECONDS', '12')))
BUILD_ID = '2026-10-28-V16-MEM-LOW-RAM-SKIP-VIDEO'
LOG = log = logging.getLogger('tg_to_vk_max')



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


def vk_photo_backoff_start() -> None:
    """Сохраняем cooldown в /data, чтобы Redeploy не заставил грузить фото сразу."""
    until = time.time() + VK_PHOTO_BACKOFF_SECONDS
    tmp = VK_PHOTO_BACKOFF_STATE.with_suffix('.tmp')
    tmp.write_text(json.dumps({'retry_after': until}), encoding='utf-8')
    tmp.replace(VK_PHOTO_BACKOFF_STATE)
    LOG.warning('ВК: фото не принято загрузочным сервером; пауза %d мин. '
                'MAX продолжает работать, ВК Канал и Истории дождутся записи.',
                VK_PHOTO_BACKOFF_SECONDS // 60)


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
        self._obtained_at = 0.0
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
        if not force and self._token and time.monotonic() - self._obtained_at < 40 * 60:
            return self._token
        # Original cURL should be kept private. Read it only when a new token is needed.
        if self._curl_text is not None:
            curl_text = self._curl_text
        else:
            curl_path = self.path
            if curl_path is None:
                raise RuntimeError('Не указан файл cURL для web_token')
            curl_text = curl_path.read_text(encoding='utf-8-sig')
        url, headers, fields = self._parse(curl_text)
        # login.vk.ru may close an otherwise valid connection without a reply.
        # Retry token exchange with the same secure credentials, but never log
        # request headers, cookies, parameters or response body.
        response = None
        for attempt in range(1, 4):
            try:
                response = self._session.post(
                    url, headers=headers, data=fields,
                    timeout=(15, 35), allow_redirects=False,
                )
                status = response.status_code
                if status in (408, 425, 429, 500, 502, 503, 504) and attempt < 3:
                    LOG.warning('ВК: временная ошибка обновления токена HTTP %d '
                                '(попытка %d/3)', status, attempt)
                    time.sleep(2 * attempt)
                    continue
                if status in (401, 403):
                    raise RuntimeError('ВК отклонил авторизацию (HTTP %d). '
                                       'Возможно, нужно обновить cURL из браузера' % status)
                response.raise_for_status()
                break
            except (requests.ConnectionError, requests.Timeout):
                if attempt == 3:
                    raise RuntimeError('ВК: соединение при обновлении токена '
                                       'оборвалось 3 раза. Попробую позже') from None
                LOG.warning('ВК: соединение при обновлении токена оборвалось '
                            '(попытка %d/3); повторяю', attempt)
                time.sleep(2 * attempt)
            except requests.RequestException:
                raise RuntimeError('ВК: ошибка HTTP при обновлении токена; '
                                   'проверь соединение и актуальность cURL') from None
        try:
            result = response.json()
        except ValueError as exc:
            raise RuntimeError('web_token вернул не JSON; браузерная сессия могла истечь') from exc
        if result.get('type') != 'okay':
            info = result.get('error_info')
            # Don't print arbitrary server strings that might include credentials.
            error = str(info) if isinstance(info, str) and len(info) < 180 else 'неуспешный ответ'
            raise RuntimeError('VK web_token: ' + error)
        details = result.get('data', {})
        token = details.get('access_token') if isinstance(details, dict) else None
        if not isinstance(token, str) or not token:
            raise RuntimeError('web_token не вернул data.access_token')
        self._token = token
        self._obtained_at = time.monotonic()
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


def telegram_html(message) -> str:
    """Конвертирует Telegram entities в разрешённые MAX HTML-теги.

    Не преобразует пробелы, пустые строки и символы из исходного текста.
    """
    raw = message.raw_text or ""
    if not raw:
        return ""
    openings = defaultdict(list)
    closings = defaultdict(list)
    for order, entity in enumerate(message.entities or []):
        start = to_index(raw, entity.offset)
        end = to_index(raw, entity.offset + entity.length)
        if not 0 <= start < end <= len(raw):
            continue
        tag = None
        if isinstance(entity, types.MessageEntityBold):
            tag = ("<b>", "</b>")
        elif isinstance(entity, types.MessageEntityItalic):
            tag = ("<i>", "</i>")
        elif isinstance(entity, types.MessageEntityUnderline):
            tag = ("<u>", "</u>")
        elif isinstance(entity, types.MessageEntityStrike):
            tag = ("<s>", "</s>")
        elif isinstance(entity, types.MessageEntityCode):
            tag = ("<code>", "</code>")
        elif isinstance(entity, types.MessageEntityPre):
            tag = ("<pre>", "</pre>")
        elif isinstance(entity, types.MessageEntityBlockquote):
            tag = ("<blockquote>", "</blockquote>")
        elif isinstance(entity, types.MessageEntityTextUrl):
            url = entity.url or ""
            if urlsplit(url).scheme in {"https", "http"}:
                tag = (f'<a href="{html.escape(url, quote=True)}">', "</a>")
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
        if mime.startswith("image/"):
            return "image"
        if mime.startswith("video/"):
            return "video"
        if mime.startswith("audio/"):
            return "audio"
        return "file"
    return None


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
        response = self.http.post(
            API + "/uploads", params={"type": kind}, timeout=(15, 40)
        )
        response.raise_for_status()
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
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        with path.open("rb") as f:
            response = requests.post(
                upload_url,
                headers=media_headers,
                files={"data": (path.name, f, mime)},
                timeout=(20, 240),
                verify=self.http.verify,
            )
        response.raise_for_status()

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
        # Иногда MAX обрабатывает вложение ещё несколько секунд после загрузки.
        for attempt in range(7):
            response = self.http.post(
                API + "/messages",
                params={"chat_id": self.chat_id},
                json=data,
                timeout=(15, 45),
            )
            if response.status_code < 400:
                result = response.json()
                if not isinstance(result, dict) or "message" not in result:
                    raise RuntimeError(f"Неожиданный ответ MAX: {result}")
                return result
            try:
                error = response.json()
            except ValueError:
                error = {"raw": response.text[:400]}
            if (
                response.status_code in {429, 500, 502, 503, 504}
                or "attachment.not.ready" in str(error)
            ) and attempt < 6:
                pause = min(2 ** (attempt + 1), 40)
                log.warning("MAX временно не готов: %s. Повтор через %s с", error, pause)
                time.sleep(pause)
                continue
            raise RuntimeError(f"MAX HTTP {response.status_code}: {error}")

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
    source_text = '\n\n'.join(str(m.raw_text or '') for m in batch if m.raw_text)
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
    """Preserve Telegram text and hashtags without exposing the channel URL.

    Keep the subscription anchor text but do not append its hidden t.me URL;
    the VK group comment already contains the channel link. Other hidden links
    are expanded to plain URLs. Telegram offsets use UTF-16 code units.
    """
    raw = message.raw_text or ''
    encoded = raw.encode('utf-16-le')
    additions = []
    seen = set()
    for entity in message.entities or []:
        if not isinstance(entity, types.MessageEntityTextUrl):
            continue
        url = (entity.url or '').strip()
        parsed = urlsplit(url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            continue
        # Only the Telegram subscription URL should be absent from the post.
        # Its anchor text ("Подписывайся на …") remains in raw_text; the URL
        # is already posted as the first comment on behalf of the VK group.
        channel = urlsplit(CHANNEL_LINK)
        if (parsed.hostname.lower().removeprefix('www.') ==
                (channel.hostname or '').lower().removeprefix('www.')
                and parsed.path.rstrip('/').casefold() == channel.path.rstrip('/').casefold()):
            continue
        if url in raw or url in seen:
            continue
        seen.add(url)
        # The whole anchor remains in the original position. Add the link at
        # the end of its text span, including the channel's subscription link.
        offset = entity.offset + entity.length
        additions.append((offset, ' ➜ ' + url))
    for offset, suffix in sorted(additions, key=lambda item: item[0], reverse=True):
        boundary = offset * 2
        if boundary <= len(encoded):
            encoded = encoded[:boundary] + suffix.encode('utf-16-le') + encoded[boundary:]
    return encoded.decode('utf-16-le').strip()


def comment_text() -> str:
    return COMMENT_MESSAGE.replace('{link}', CHANNEL_LINK).strip()


def is_photo(message) -> bool:
    if isinstance(message.media, types.MessageMediaPhoto):
        return True
    if isinstance(message.media, types.MessageMediaDocument):
        return (getattr(message.file, 'mime_type', '') or '').lower() in ('image/jpeg', 'image/png')
    return False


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
        elif path:
            file_path = Path(path)
            if not file_path.is_absolute():
                file_path = ROOT / file_path
            self.web_auth = VKWebTokenFromCurl(file_path)
        else:
            self.web_auth = None
        if not (self.explicit_user_token or self.web_auth or self.group_token):
            raise ValueError('Нужен VK_CURL_FILE, VK_USER_TOKEN или VK_GROUP_TOKEN')
        self.http = requests.Session()

    def user_token(self, force: bool = False) -> str:
        if self.explicit_user_token:
            return self.explicit_user_token
        if self.web_auth:
            return self.web_auth.token(force=force)
        return ''

    def method(self, method: str, user: bool = True, **params):
        # In case of expired user web_token, refresh ONCE. Never reveal tokens in logs.
        for attempt in range(4):
            token = (self.user_token() if user else (self.group_token or self.user_token()))
            if not token:
                raise ValueError('VK API не получил допустимый токен')
            try:
                res = self.http.post(VK_API + method,
                                     data={'access_token': token, 'v': VK_API_VERSION, **params},
                                     timeout=(15, 50))
                res.raise_for_status()
                payload = res.json()
            except (requests.ConnectionError, requests.Timeout):
                # Retry only a read-only request: publishing a wall post or
                # comment can have succeeded even if its response was lost.
                if method in ('photos.getWallUploadServer',) and attempt < 3:
                    LOG.warning('ВК: сеть оборвалась при %s (попытка %d/4)',
                                method, attempt + 1)
                    time.sleep(2 * (attempt + 1))
                    continue
                raise RuntimeError('ВК %s: ошибка соединения. '
                                   'Операция не подтверждена' % method) from None
            if 'response' in payload:
                return payload['response']
            error = payload.get('error', {})
            code = error.get('error_code', 'unknown')
            msg = error.get('error_msg', 'VK returned no response')
            if code == 5 and self.web_auth and user and attempt == 0 and not self.explicit_user_token:
                self.web_auth.token(force=True)
                continue
            if code in (6, 9, 10) and attempt < 3:
                time.sleep(min(2 ** (attempt + 1), 10))
                continue
            raise RuntimeError(f'VK {method}: ошибка {code}: {msg}')
        raise RuntimeError('Слишком много повторов VK API')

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
        for attempt in range(2):
            token = self.user_token()
            params = {'v': VK_CHANNEL_API_VERSION, 'client_id': VK_CHANNEL_CLIENT_ID}
            # Send access_token only in POST body, never the URL.
            try:
                res = self.http.post(
                    url, params=params, data={**payload, 'access_token': token},
                    timeout=(15, 45),
                )
                res.raise_for_status()
                result = res.json()
            except requests.RequestException as exc:
                # Connection may fail AFTER VK has accepted a post. Stable GUID
                # is reused on retries. If VK ignores GUID, check manually.
                raise RuntimeError('VK Канал: ошибка соединения с API; '
                                   'проверь канал перед повторной отправкой') from exc
            except ValueError as exc:
                raise RuntimeError('VK Канал: сервер вернул не JSON') from exc
            if not isinstance(result, dict):
                raise RuntimeError('VK Канал: неожиданный тип ответа')
            if 'response' in result:
                return result['response']
            err = result.get('error', {})
            code = err.get('error_code') if isinstance(err, dict) else None
            description = err.get('error_msg', 'неизвестная ошибка') if isinstance(err, dict) else 'неизвестная ошибка'
            if code == 5 and self.web_auth and not self.explicit_user_token and attempt == 0:
                self.web_auth.token(force=True)
                continue
            raise RuntimeError('VK Канал: ошибка API %s: %s' % (code, description))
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
                        timeout=(20, 180),
                    )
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

    def post(self, text: str, attachments: list[str], guid: str) -> int:
        params = dict(owner_id=-VK_GROUP_ID, from_group=1, message=text,
                      attachments=','.join(attachments), guid=guid)
        # Multiple photos in ONE wall post, shown as a swipable carousel where
        # the VK client supports the primary_attachments_mode parameter.
        if VK_CAROUSEL and len(attachments) > 1:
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
            r'photo-?\d+_\d+(?:_[A-Za-z0-9]+)?', attachment):
        return None
    if item.get('digest') != _saved_photo_digest(path):
        return None
    return attachment


def saved_photo_put(message_id: int, path: Path, attachment: str) -> None:
    if not re.fullmatch(r'photo-?\d+_\d+(?:_[A-Za-z0-9]+)?', attachment):
        raise ValueError('Невозможно сохранить некорректную ссылку на фото ВК')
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


def read_max_last_id() -> int | None:
    if not MAX_STATE.exists():
        return None
    value = json.loads(MAX_STATE.read_text(encoding='utf-8'))
    return int(value['last_id'])


def save_max_last_id(mid: int):
    MAX_STATE.parent.mkdir(parents=True, exist_ok=True)
    temp = MAX_STATE.with_suffix('.tmp')
    temp.write_text(json.dumps({'last_id': int(mid)}, ensure_ascii=False), encoding='utf-8')
    temp.replace(MAX_STATE)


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
    """Skip an entire Telegram album when any attachment is not a VK photo.

    Link previews do not count as attachments, so regular text/link posts stay.
    Detection uses Telegram metadata only: no file download or VK API request.
    """
    media = media_messages(batch)
    if any(media_type(m) == 'video' for m in media):
        return 'видео'
    if any(not is_photo(m) for m in media):
        return 'неподдерживаемое вложение'
    if len(media) > 10:
        return 'больше 10 фотографий в альбоме'
    return None


async def download_once(tg: TelegramClient, batch: list, directory: Path) -> dict[int, Path]:
    """Shared files for two destinations. Originals are not recompressed or modified."""
    files = {}
    for msg in media_messages(batch):
        path = await tg.download_media(msg, file=str(directory))
        if not isinstance(path, str) or not path:
            raise RuntimeError(f'Telegram не сохранил файл для сообщения {msg.id}')
        files[msg.id] = Path(path)
        LOG.info('Скачано из Telegram: %s', files[msg.id].name)
    return files


async def publish_vk(vk: VK, batch: list, files: dict[int, Path], previous_last_id: int):
    """Preserve VK logic, including resumed first comment and swipable photo album."""
    text = '\n\n'.join(filter(None, (telegram_text(m) for m in batch if m.raw_text)))
    media = media_messages(batch)
    photos = [m for m in media if is_photo(m)]
    unsupported = [m for m in media if not is_photo(m)]
    if len(photos) > 10:
        raise ValueError('ВКонтакте: больше 10 фото в одном альбоме')
    # Defensive check: these batches must already be skipped by process_scan.
    if unsupported:
        raise ValueError('ВК: в публикации неподдерживаемое вложение; пропускать всю публикацию')
    attachments = []
    for index, message in enumerate(photos, start=1):
        filepath = files[message.id]
        previous = await asyncio.to_thread(saved_photo_get, message.id, filepath)
        if previous:
            LOG.info('ВК: фото %d/%d (Telegram ID %d) уже загружено; '
                     'использую сохранённое вложение', index, len(media), message.id)
            attachments.append(previous)
            continue
        LOG.info('ВК: загружаю фото %d/%d (Telegram ID %d)',
                 index, len(media), message.id)
        try:
            attachment = await asyncio.to_thread(vk.upload_photo, filepath)
        except Exception:
            LOG.warning('ВК: загрузка фото %d/%d (Telegram ID %d) не завершена',
                        index, len(media), message.id)
            raise
        # Сохраняем СРАЗУ после photos.saveWallPhoto, ещё до следующего фото.
        # При сбое посреди альбома повторно загружать успешные фото не нужно.
        await asyncio.to_thread(saved_photo_put, message.id, filepath, attachment)
        attachments.append(attachment)
    if not text.strip() and not attachments:
        checkpoint_save(batch[-1].id)
        return attachments
    guid = f'tg_{VK_GROUP_ID}_{batch[0].id}_{batch[-1].id}'
    post_id = await asyncio.to_thread(vk.post, text, attachments, guid)
    # Сохраняем адрес поста ДО комментария — для надёжной доставки анонса
    # в VK Канал при сбое комментариев, MAX или перезапуске Worker.
    wall_post_links_save(batch[-1].id, post_id, attachments[0] if attachments else '')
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
    LOG.info('ВК: готово, %d фото; https://vk.ru/wall-%s_%s',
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


async def publish_max(max_client: MaxClient, batch: list, files: dict[int, Path]):
    """Preserve MAX HTML entities and upload protocol."""
    text = '\n\n'.join(telegram_html(m) for m in batch if m.raw_text)
    if len(text) > 4000:
        raise ValueError('MAX: текст длиннее 4000 символов')
    media = [(m, media_type(m)) for m in media_messages(batch)]
    if any(kind is None for _, kind in media):
        raise ValueError('MAX: неподдерживаемый тип вложения')
    if len(media) > 12 or (any(kind in {'audio', 'file'} for _, kind in media) and len(media) > 1):
        raise ValueError('MAX: неподдерживаемое сочетание или количество вложений')
    attachments = []
    for msg, kind in media:
        if kind is None:
            raise ValueError('MAX: неподдерживаемый тип вложения')
        path = files[msg.id]
        ext = path.suffix.lower()
        if kind == 'image' and ext not in {
            '.jpg', '.jpeg', '.png', '.gif', '.tif', '.tiff', '.bmp', '.heic'
        }:
            kind = 'file'
        if kind == 'video' and ext not in {'.mp4', '.mov', '.mkv', '.webm'}:
            raise ValueError(f'MAX: расширение видео {ext} не поддерживается')
        attachments.append(await asyncio.to_thread(max_client.upload, path, kind))
    if len(attachments) > 1 and any(a['type'] == 'file' for a in attachments):
        raise ValueError('MAX: нельзя объединять документ и фото')
    if attachments:
        await asyncio.sleep(2)
    if not text and not attachments:
        save_max_last_id(batch[-1].id)
        return
    await asyncio.to_thread(max_client.send, text, attachments)
    save_max_last_id(batch[-1].id)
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
    except Exception:
        LOG.exception('ВК: пост %s уже есть, но комментарий ещё не добавлен; повторю позже', pid)
        return False
    checkpoint_save(int(pending['last_id']))
    LOG.info('ВК: восстановлен комментарий к https://vk.ru/wall-%s_%s', VK_GROUP_ID, pid)
    return True


async def process_scan(tg, source, vk: VK, max_client: MaxClient,
                       vk_last: int, max_last: int,
                       channel_last: int | None = None,
                       story_last: int | None = None) -> tuple[int, int, int | None, int | None]:
    """Independent progress and errors for VK group, MAX, VK Channel and VK Stories."""
    vk_blocked = not await recover_vk_comment(vk)
    if vk_photo_backoff_remaining() > 0:
        vk_blocked = True
    if not vk_blocked:
        restored_vk_last = checkpoint_load()
        if restored_vk_last is not None:
            vk_last = restored_vk_last
    max_blocked = False
    channel_blocked = False
    story_blocked = bool(VK_STORY_ENABLED and
                         (story_checkpoint_read().get('pending') or story_backoff_remaining() > 0))
    lower_bounds = [vk_last, max_last]
    if VK_CHANNEL_ENABLED and channel_last is not None:
        lower_bounds.append(channel_last)
    if VK_STORY_ENABLED and story_last is not None and not story_blocked:
        lower_bounds.append(story_last)
    bottom = min(lower_bounds)
    messages = [m async for m in tg.iter_messages(source, min_id=bottom, reverse=True)]
    for batch in batches(messages):
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=ALBUM_DELAY_SECONDS)
        if any(m.date > cutoff for m in batch):
            break
        last = int(batch[-1].id)
        send_vk = not vk_blocked and last > vk_last
        send_max = not max_blocked and last > max_last
        send_channel = (VK_CHANNEL_ENABLED and channel_last is not None
                        and not channel_blocked and last > channel_last)
        send_story = (VK_STORY_ENABLED and story_last is not None
                      and not story_blocked and last > story_last)
        # Skip the *whole* Telegram post, including any caption and photo mixed
        # with a video. Advance only the delivery checkpoints eligible for this
        # scan, independently, and do not call platform APIs or download media.
        # This prevents TG 266 MP4 from being retried forever on any platform.
        skip_reason = skipped_batch_reason(batch)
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
            continue
        with tempfile.TemporaryDirectory(prefix='tg_vk_max_') as dirname:
            try:
                # Даже при восстановлении только VK Истории берём первые
                # 5 фото напрямую из Telegram. CDN ВК иногда отдаёт 429/500.
                # Video and unsupported attachments were skipped above, before
                # creating any downloads or platform publication jobs.
                required_batch = (batch if send_max else
                                  [m for m in batch if is_photo(m)])
                if send_story and not (send_vk or send_max or send_channel):
                    required_batch = required_batch[:5]
                files = (await download_once(tg, required_batch, Path(dirname))
                         if required_batch else {})
            except Exception:
                LOG.exception('Telegram: не удалось скачать файлы для ID %s', last)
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
                    LOG.error('%s: ошибка на Telegram ID %d, повторю позже',
                              name, last, exc_info=(type(result), result, result.__traceback__))
                    if name == 'ВКонтакте':
                        vk_blocked = True
                    else:
                        max_blocked = True
                elif name == 'ВКонтакте':
                    vk_last = last
                else:
                    max_last = last
            # Анонс только ПОСЛЕ успешного wall.post. Если группа недоступна,
            # канал подождёт; MAX продолжит работу независимо.
            if send_channel and not wall_post_for_batch(batch):
                channel_blocked = True
            elif send_channel:
                try:
                    await publish_vk_channel(vk, batch, files)
                except Exception:
                    LOG.exception('VK Канал: ошибка на Telegram ID %d; попробую позже', last)
                    channel_blocked = True
                else:
                    channel_last = last
            # История публикуется ТОЛЬКО после реального wall.post, отдельно от
            # MAX/Канала. Сбои историй не заставляют повторять пост в группе.
            if send_story and not wall_post_for_batch(batch):
                story_blocked = True
            elif send_story:
                try:
                    await publish_vk_story(vk, batch, files)
                except Exception as exc:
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


async def autopost(once: bool = False):
    vk = VK()
    max_client = MaxClient(required('MAX_TOKEN'), int(required('MAX_CHAT_ID')))
    api_id = int(required('TG_API_ID'))
    api_hash = required('TG_API_HASH')
    if not SOURCE:
        raise ValueError('Не заполнен TG_CHANNEL')

    manual_action = os.getenv('VK_STORY_PENDING_ACTION', '').strip().lower()
    if manual_action in ('confirm', 'retry'):
        resolve_story_pending(manual_action)
    elif manual_action:
        raise ValueError('VK_STORY_PENDING_ACTION: допустимы только confirm или retry')

    session_string = os.getenv('TG_SESSION_STRING', '').strip()
    session = StringSession(session_string) if session_string else LOCAL_SESSION
    async with TelegramClient(session, api_id, api_hash) as tg:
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
        while True:
            try:
                vk_last, max_last, channel_last, story_last = await process_scan(
                    tg, source, vk, max_client, vk_last, max_last, channel_last, story_last)
            except Exception:
                LOG.exception('Ошибка обращения к Telegram, повторю запрос')
            if once:
                break
            await asyncio.sleep(POLL_SECONDS)


def show_status():
    print('VK checkpoint:', CHECKPOINT, checkpoint_read() if CHECKPOINT.exists() else 'не создан')
    print('MAX checkpoint:', MAX_STATE, read_max_last_id() if MAX_STATE.exists() else 'не создан')
    print('VK Channel checkpoint:', VK_CHANNEL_STATE, read_channel_last_id() if VK_CHANNEL_STATE.exists() else 'не создан')
    print('VK wall post mappings:', VK_WALL_LINKS_STATE, len(wall_post_links_load()))
    print('VK saved photo cache:', VK_SAVED_PHOTO_CACHE, len(_saved_photo_cache_read()))
    print('VK_CHANNEL_ENABLED:', VK_CHANNEL_ENABLED)
    story_progress = story_checkpoint_read()
    print('VK_STORY_ENABLED:', VK_STORY_ENABLED)
    print('VK Story checkpoint:', VK_STORY_STATE, story_progress)
    print('Telegram session file:', LOCAL_SESSION + '.session')
    print('TG_SESSION_STRING установлен:', bool(os.getenv('TG_SESSION_STRING', '').strip()))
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
    args = parser.parse_args()
    if args.status:
        show_status()
    elif args.story_confirm:
        resolve_story_pending('confirm')
    elif args.story_retry:
        resolve_story_pending('retry')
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
    main()
