"""Bridge private messages sent to your bot into your protected public channel.

Used together with tg_to_both.py, which reads the owner's private chat with the bot.
No credentials are stored in this file, logs, or SQLite database.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import tempfile
import shutil
import uuid
from urllib.parse import quote
from pathlib import Path

import requests
import image_branding

LOG = logging.getLogger("tg_protected_bridge")
ALBUM_HOLD_SECONDS = 12
RETRY_SECONDS = 15


class BridgeError(Exception):
    pass


class BridgeRejected(BridgeError):
    """Explicit Telegram API rejection, not an ambiguous delivery."""


class BotAPI:
    def __init__(self, token: str):
        self._url = "https://api.telegram.org/bot" + token + "/"
        self._http = requests.Session()
        self._http.max_redirects = 0
        self._file_url = "https://api.telegram.org/file/bot" + token + "/"

    def call(self, method: str, payload: dict, timeout: int = 30, uploads: dict | None = None):
        try:
            if uploads:
                fields = {key: json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list, bool)) else str(value)
                          for key, value in payload.items()}
                # Stream a disk-backed multipart body instead of allocating a full
                # album in RAM on a small Worker. Field names are internal constants.
                boundary = uuid.uuid4().hex
                with tempfile.TemporaryFile(mode='w+b') as body:
                    for key, value in fields.items():
                        body.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n'.encode())
                        body.write(value.encode('utf-8') + b'\r\n')
                    for key, path in uploads.items():
                        body.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"; filename="{path.name}"\r\nContent-Type: image/jpeg\r\n\r\n'.encode())
                        with path.open('rb') as source:
                            shutil.copyfileobj(source, body, length=65536)
                        body.write(b'\r\n')
                    body.write(f'--{boundary}--\r\n'.encode())
                    body.seek(0)
                    response = self._http.post(self._url + method, data=body,
                        headers={'Content-Type': f'multipart/form-data; boundary={boundary}'}, timeout=timeout)
            else:
                response = self._http.post(self._url + method, json=payload, timeout=timeout)
            response_json = response.json()
        except requests.RequestException as exc:
            # Don't print RequestException: its URL may contain the bot token.
            raise BridgeError(f"{method}: ошибка сети ({type(exc).__name__})") from None
        except ValueError:
            raise BridgeError(f"{method}: ответ Telegram не JSON") from None
        if not isinstance(response_json, dict) or not response_json.get("ok"):
            code = response_json.get("error_code", "?") if isinstance(response_json, dict) else "?"
            # Never print raw HTTP URLs or response bodies containing secrets.
            error_type = BridgeRejected if type(code) is int and code in (400, 401, 403, 404, 429) else BridgeError
            raise error_type(f"{method}: Telegram API вернул ошибку {code if type(code) is int else '?'}")
        return response_json.get("result")


    def download(self, file_id: str, path: Path):
        info = self.call('getFile', {'file_id': file_id}, timeout=30)
        remote = info.get('file_path') if isinstance(info, dict) else None
        if not isinstance(remote, str) or not remote or remote.startswith('/') or '..' in remote.split('/'):
            raise BridgeError('getFile: нет допустимого пути к фотографии')
        if info.get('file_size', 0) > 20_000_000:
            raise BridgeError('getFile: фотография больше лимита облачного Bot API (20 МБ)')
        try:
            with self._http.get(self._file_url + quote(remote, safe='/'), stream=True, timeout=(15, 90)) as response:
                response.raise_for_status()
                total = 0
                with path.open('wb') as output:
                    for chunk in response.iter_content(65536):
                        total += len(chunk)
                        if total > 20_000_000:
                            raise BridgeError('Фотография больше лимита облачного Bot API (20 МБ)')
                        output.write(chunk)
        except requests.RequestException as exc:
            raise BridgeError(f'Загрузка фото: ошибка сети ({type(exc).__name__})') from None


def data_directory() -> Path:
    base = Path(os.getenv("DATA_DIR") or ("/data" if Path("/data").is_dir() else Path(__file__).resolve().parent))
    root = base if base.name == "protected_pipeline" else base / "protected_pipeline"
    root.mkdir(parents=True, exist_ok=True)
    return root


def connect_db(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(str(path))
    db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS pending (
                   update_id INTEGER PRIMARY KEY,
                   message_id INTEGER NOT NULL,
                   media_group_id TEXT NOT NULL,
                   received REAL NOT NULL
                  )""")
    db.execute("""CREATE TABLE IF NOT EXISTS delivered (
                   source_message_id INTEGER PRIMARY KEY,
                   dest_message_id INTEGER,
                   delivered_at REAL NOT NULL
                  )""")
    # Migration is additive: preserve offset, pending queue and delivered IDs.
    if 'payload' not in {row[1] for row in db.execute('PRAGMA table_info(pending)')}:
        db.execute('ALTER TABLE pending ADD COLUMN payload TEXT')
    db.commit()
    return db


def saved_offset(db: sqlite3.Connection) -> int:
    item = db.execute("SELECT value FROM meta WHERE key='offset'").fetchone()
    return int(item[0]) if item else 0


def bootstrap_updates(db: sqlite3.Connection, api: BotAPI) -> None:
    """On first-ever launch skip historical bot messages; do not repost old drafts.

    Subsequent restarts use a durable offset and queued messages are kept.
    Telegram Bot API supports offset=-1 to read only the latest pending update.
    """
    if db.execute("SELECT 1 FROM meta WHERE key='offset'").fetchone():
        return
    # A crash between enqueue and first offset save would leave pending messages.
    if db.execute("SELECT 1 FROM pending LIMIT 1").fetchone():
        return
    updates = api.call("getUpdates", {
        "offset": -1, "limit": 1, "timeout": 0,
        "allowed_updates": ["message"],
    }, timeout=15)
    if not isinstance(updates, list):
        raise BridgeError("getUpdates: неверный ответ начальной синхронизации")
    last = max((int(u["update_id"]) for u in updates), default=-1)
    with db:
        db.execute("INSERT OR REPLACE INTO meta (key,value) VALUES ('offset',?)",
                   (str(last+1 if last>=0 else 0),))
    if last >= 0:
        LOG.info("Зеркало Telegram: старые сообщения боту до первого запуска пропущены; "
                 "новые публикуются после старта")


def enqueue_updates(db: sqlite3.Connection, updates: list, owner_id: int):
    offset = saved_offset(db)
    accepted = 0
    for update in updates:
        update_id = int(update["update_id"])
        offset = max(offset, update_id + 1)
        message = update.get("message")
        if not isinstance(message, dict):
            continue
        sender_id = (message.get("from") or {}).get("id")
        chat = message.get("chat") or {}
        if (sender_id != owner_id or chat.get("id") != owner_id
                or chat.get("type") != "private"):
            continue
        if not isinstance(message.get("message_id"), int):
            continue
        if (message.get("text") or "").startswith("/") and not any(
            k in message for k in ("photo", "video", "document", "audio", "animation")
        ):
            continue  # /start and service commands aren't posts
        payload = {k: message[k] for k in ('photo', 'document', 'video', 'audio', 'animation',
                  'caption', 'caption_entities', 'has_media_spoiler', 'show_caption_above_media') if k in message}
        db.execute("INSERT OR IGNORE INTO pending (update_id,message_id,media_group_id,received,payload) VALUES (?, ?, ?, ?, ?)", (
            update_id, message["message_id"],
            str(message.get("media_group_id") or ""), time.time(), json.dumps(payload, ensure_ascii=False)))
        accepted += 1
    db.execute("INSERT INTO meta (key,value) VALUES ('offset',?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(offset),))
    db.commit()  # persist queued updates BEFORE acknowledging them to Bot API
    return accepted


def next_ready_batch(db: sqlite3.Connection, now: float | None = None):
    now = time.time() if now is None else now
    first = db.execute(
        "SELECT update_id, message_id, media_group_id, received "
        "FROM pending ORDER BY update_id LIMIT 1"
    ).fetchone()
    if first is None:
        return None
    if first[2]:
        rows = db.execute(
            "SELECT update_id, message_id, media_group_id, received FROM pending "
            "WHERE media_group_id=? ORDER BY message_id", (first[2],)).fetchall()
        if now - max(row[3] for row in rows) < ALBUM_HOLD_SECONDS:
            return None
        if len(rows) > 100:
            raise BridgeError("Слишком много сообщений в одном медиагруппе")
        return rows
    return [first]


def image_file_id(message: dict) -> str | None:
    photos = message.get('photo') or []
    if photos:
        return max(photos, key=lambda p: (p.get('width', 0) * p.get('height', 0), p.get('file_size', 0))).get('file_id')
    doc = message.get('document') or {}
    if not message.get('animation') and image_branding.is_image_document(doc.get('mime_type', ''), doc.get('file_name', '')):
        return doc.get('file_id')
    return None


def caption_fields(message: dict) -> dict:
    return {key: message[key] for key in ('caption', 'caption_entities') if key in message}


def send_branded(api: BotAPI, messages: list[dict], public_chat: str, before_send=lambda: None):
    """Keep captions, UTF-16 entities, media order and protected publishing."""
    with tempfile.TemporaryDirectory(prefix='tg_logo_') as tmp:
        root = Path(tmp)
        uploads = {}
        media = []
        # Telegram requires document-only albums if a regular document is present.
        documents = len(messages) > 1 and any(m.get('document') and not image_file_id(m) for m in messages)
        for i, message in enumerate(messages):
            fid = image_file_id(message)
            if fid:
                original = root / f'original_{i}'
                api.download(fid, original)
                photo = image_branding.brand_image(original, root / f'photo_{i}.jpg')
                original.unlink(missing_ok=True)
                key = f'file{i}'
                uploads[key] = photo
                item = {'type': 'document' if documents else 'photo', 'media': 'attach://' + key}
            else:
                kind = next((k for k in ('video', 'document', 'audio') if message.get(k)), None)
                if not kind or not message[kind].get('file_id'):
                    raise BridgeError('Неподдерживаемое вложение в смешанном альбоме')
                item = {'type': kind, 'media': message[kind]['file_id']}
            item.update(caption_fields(message))
            if item['type'] in ('photo', 'video'):
                for key in ('has_media_spoiler', 'show_caption_above_media'):
                    if key in message:
                        item[key] = message[key]
            media.append(item)
        if len(media) == 1:
            item = media[0]
            fields = {'chat_id': public_chat, 'protect_content': True, **caption_fields(messages[0])}
            fields.update({k: v for k, v in item.items() if k in ('has_media_spoiler', 'show_caption_above_media')})
            # Multipart file is supplied under the actual sendPhoto parameter.
            before_send()
            return api.call('sendPhoto', fields, timeout=120, uploads={'photo': uploads['file0']})
        before_send()
        return api.call('sendMediaGroup', {'chat_id': public_chat, 'protect_content': True, 'media': media},
                        timeout=180, uploads=uploads)


def bridge_pending(db):
    row = db.execute("SELECT value FROM meta WHERE key='delivery_intent'").fetchone()
    return json.loads(row[0]) if row else None


def bridge_status():
    path = data_directory() / 'protected_bridge.sqlite3'
    if not path.exists():
        return None
    db = connect_db(path)
    try:
        return bridge_pending(db)
    finally:
        db.close()


def bridge_resolve(action, mid, db=None):
    own = db is None
    if own:
        path = data_directory() / 'protected_bridge.sqlite3'
        if not path.exists():
            return False
        db = connect_db(path)
    try:
        pending = bridge_pending(db)
        if not pending or pending['ids'][-1] != mid:
            LOG.warning('Telegram: нет ожидающей отправки с ID %d', mid)
            return False
        if action not in ('confirm', 'retry'):
            raise ValueError('Telegram: допустимы confirm/retry')
        with db:
            if action == 'confirm':
                db.executemany('INSERT OR REPLACE INTO delivered VALUES (?,?,?)',
                               [(source, None, time.time()) for source in pending['ids']])
                db.executemany('DELETE FROM pending WHERE update_id=?',
                               [(uid,) for uid in pending['updates']])
            db.execute("DELETE FROM meta WHERE key='delivery_intent'")
        LOG.warning('Telegram: ручное действие %s для ID %d', action, mid)
        return True
    finally:
        if own:
            db.close()


def publish_pending(db: sqlite3.Connection, api: BotAPI, owner_id: int, public_chat: str) -> int:
    completed = 0
    while True:
        if bridge_pending(db):
            return completed
        batch = next_ready_batch(db)
        if not batch:
            return completed
        ids = sorted(set(int(r[1]) for r in batch))
        payloads = [db.execute('SELECT payload FROM pending WHERE update_id=?', (r[0],)).fetchone()[0]
                    for r in sorted(batch, key=lambda r: r[1])]
        messages = [json.loads(raw) if raw is not None else {} for raw in payloads]
        branding = (image_branding.enabled() and all(raw is not None for raw in payloads)
                    and any(image_file_id(m) for m in messages))
        def reserve():
            intent = {'ids': ids, 'updates': [r[0] for r in batch]}
            with db:
                db.execute("INSERT INTO meta(key,value) VALUES ('delivery_intent',?)", (json.dumps(intent),))
        try:
            if branding:
                result = send_branded(api, messages, public_chat, before_send=reserve)
            elif len(ids) == 1:
                reserve()
                result = api.call("copyMessage", {
                    "chat_id": public_chat, "from_chat_id": owner_id,
                    "message_id": ids[0], "protect_content": True,
                }, timeout=60)
            else:
                reserve()
                result = api.call("copyMessages", {
                    "chat_id": public_chat, "from_chat_id": owner_id,
                    "message_ids": ids, "protect_content": True,
                }, timeout=90)
        except BridgeRejected:
            with db:
                db.execute("DELETE FROM meta WHERE key='delivery_intent'")
            raise
        except Exception:
            if bridge_pending(db):
                LOG.error('Telegram: неопределённая отправка ID %d; проверьте канал и --status', ids[-1])
            raise
        if len(ids) == 1:
            if not isinstance(result, dict) or not result.get('message_id'):
                raise BridgeError('Telegram: нет подтверждения публикации')
        elif not isinstance(result, list) or len(result) != len(ids) or any(not isinstance(v, dict) or not v.get('message_id') for v in result):
            raise BridgeError('Telegram: опубликованы не все элементы альбома')
        if branding:
            LOG.info('Логотип: Telegram, обработано %d фото', sum(bool(image_file_id(m)) for m in messages))
        elif image_branding.enabled() and any(raw is None for raw in payloads):
            LOG.warning('Старая очередь Telegram: публикация без новой обработки логотипа')
        public_ids = [int(result["message_id"])] if len(ids) == 1 else [
            int(v["message_id"]) for v in result
        ]
        # Confirm delivery and clear intent in one SQLite transaction.
        with db:
            db.executemany("INSERT OR REPLACE INTO delivered VALUES (?,?,?)",
                           [(source, dest, time.time()) for source, dest in zip(ids, public_ids)])
            db.executemany("DELETE FROM pending WHERE update_id=?", [(r[0],) for r in batch])
            db.execute("DELETE FROM meta WHERE key='delivery_intent'")
        completed += len(batch)
        LOG.info("Telegram: опубликовано в защищённый канал, %d сообщений (исходные ID %s)",
                 len(ids), ",".join(map(str, ids)))


def worker():
    token = os.getenv("TG_BOT_TOKEN", "").strip()
    public_chat = os.getenv("TG_PUBLIC_CHANNEL", "@your_channel").strip()
    owner_raw = os.getenv("TG_OWNER_ID", "").strip()
    if not token or not owner_raw.isdecimal() or not public_chat:
        LOG.error("Не заданы TG_BOT_TOKEN, TG_OWNER_ID, TG_PUBLIC_CHANNEL; зеркало отключено")
        return
    owner_id = int(owner_raw)
    db = connect_db(data_directory() / "protected_bridge.sqlite3")
    api = BotAPI(token)
    action_raw = os.getenv('TG_BRIDGE_PENDING_ACTION', '').strip().lower()
    if action_raw:
        action, sep, mid = action_raw.partition(':')
        if not sep or action not in ('confirm', 'retry') or not mid.isdecimal():
            LOG.error('TG_BRIDGE_PENDING_ACTION: нужен confirm:ID или retry:ID')
        else:
            bridge_resolve(action, int(mid), db)
    pending = bridge_pending(db)
    if pending:
        LOG.error('Telegram: отправка ID %d не подтверждена; проверьте канал и --status', pending['ids'][-1])
    # Не публикуем накопленные до первого запуска старые сообщения боту.
    # Если Telegram недоступен, первый запуск повторит инициализацию ниже,
    # вместо того чтобы подтверждать несуществующий offset.
    while True:
        try:
            bootstrap_updates(db, api)
            break
        except BridgeError as exc:
            LOG.warning("Зеркало Telegram: начальная синхронизация не удалась: %s", exc)
            time.sleep(RETRY_SECONDS)
    LOG.info("Зеркало Telegram запущено. Источник: личный чат с ботом; назначение: %s", public_chat)
    retry_after = 0.0
    while True:
        if time.monotonic() >= retry_after:
            try:
                publish_pending(db, api, owner_id, public_chat)
            except BridgeError as exc:
                LOG.warning("Зеркало Telegram: %s; повтор через %d с", exc, RETRY_SECONDS)
                retry_after = time.monotonic() + RETRY_SECONDS
            except Exception as exc:
                LOG.warning("Зеркало Telegram: ошибка обработки %s", type(exc).__name__)
                retry_after = time.monotonic() + RETRY_SECONDS
        try:
            updates = api.call("getUpdates", {
                "offset": saved_offset(db),
                "limit": 100,
                "timeout": 3,
                "allowed_updates": ["message"],
            }, timeout=15)
            if not isinstance(updates, list):
                raise BridgeError("getUpdates: неверный тип ответа")
            enqueue_updates(db, updates, owner_id)
        except BridgeError as exc:
            LOG.warning("Зеркало Telegram: %s", exc)
            time.sleep(5)
        except Exception as exc:
            LOG.warning("Зеркало Telegram: ошибка %s", type(exc).__name__)
            time.sleep(5)


def start_background() -> threading.Thread:
    if not os.getenv("TG_BOT_TOKEN", "").strip():
        raise RuntimeError("Добавьте TG_BOT_TOKEN в переменные Deplexo")
    thread = threading.Thread(target=worker, name="protected-tg-bridge", daemon=True)
    thread.start()
    return thread
