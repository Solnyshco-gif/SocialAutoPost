"""Independent opt-in X API v2 queue. No raw credentials or API bodies in logs."""
from __future__ import annotations
import asyncio
import hashlib
import json
import logging
import os
import tempfile
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from PIL import Image, ImageOps
import video_media

LOG = logging.getLogger('tg_to_vk_max')
API = 'https://api.x.com/2'
SCOPES = {'tweet.read', 'tweet.write', 'users.read', 'media.write', 'offline.access'}

class XError(RuntimeError):
    def __init__(self, message, *, transient=False, delay=300):
        super().__init__(message)
        self.transient, self.delay = transient, delay

class XUncertain(XError):
    pass

def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.x-state-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
            f.flush(); os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)

def read_json(path):
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            raise ValueError()
        return data
    except (OSError, ValueError):
        raise XError('Повреждён журнал X; восстановите из резервной копии') from None

def env_int(name, default, low, high):
    try:
        n = int(os.getenv(name, str(default)))
    except ValueError:
        raise XError(f'Некорректная настройка {name}') from None
    if not low <= n <= high:
        raise XError(f'{name}: допустимо {low}–{high}')
    return n

def weight(ch):
    # Conservative X weighted counting; complex emoji may be overcounted, never undercounted.
    n = ord(ch)
    return 1 if n <= 0x10ff or 0x2000 <= n <= 0x200d or 0x2010 <= n <= 0x201f or 0x2032 <= n <= 0x2037 else 2

def shorten(text):
    text = unicodedata.normalize('NFC', text).strip()
    if sum(map(weight, text)) <= 280:
        return text
    used = 0
    end = 0
    for ch in text:
        if used + weight(ch) > 278:
            break
        used += weight(ch); end += 1
    part = text[:end].rstrip()
    cut = max(part.rfind(' '), part.rfind('\n'))
    if cut > len(part) * .75:
        part = part[:cut].rstrip()
    while part and (unicodedata.combining(part[-1]) or part[-1] == '\u200d'):
        part = part[:-1]
    return part + '…'

def image_jpg(path):
    """Prepare a JPEG atomically so failed conversions cannot leave partial files."""
    path = Path(path)
    target = path.with_name(path.name + '.x-prepared.jpg')
    fd, temporary_name = tempfile.mkstemp(prefix='.x-image-', suffix='.jpg', dir=path.parent)
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        try:
            with Image.open(path) as src:
                if getattr(src, 'is_animated', False):
                    raise XError('Анимированные изображения не поддерживаются очередью X')
                # JPEG can be downsampled during decode; other formats are bounded before decode.
                src.draft('RGB', (2048, 2048))
                if src.width * src.height > 12_000_000:
                    raise XError('Фото слишком большое для безопасной обработки X')
                src.thumbnail((2048, 2048))
                img = ImageOps.exif_transpose(src).convert('RGBA')
                bg = Image.new('RGB', img.size, 'white')
                bg.paste(img, mask=img.getchannel('A'))
                bg.save(temporary, 'JPEG', quality=88, optimize=True)
            if temporary.stat().st_size > 5_000_000:
                raise XError('Фото превышает локальный лимит 5 МБ')
            os.replace(temporary, target)
            return target
        except (OSError, ValueError, Image.DecompressionBombError):
            raise XError('Не удалось подготовить JPG для X') from None
    finally:
        temporary.unlink(missing_ok=True)

class XClient:
    def __init__(self, directory, session=None):
        self.path = Path(directory) / 'x_oauth_tokens.json'
        self.http = session or requests.Session()
        self.client_id = os.getenv('X_CLIENT_ID', '').strip()
        self.secret = os.getenv('X_CLIENT_SECRET', '').strip()
        access = os.getenv('X_ACCESS_TOKEN', '').strip()
        refresh = os.getenv('X_REFRESH_TOKEN', '').strip()
        if not all((self.client_id, self.secret, access, refresh)):
            raise XError('Заполните X_CLIENT_ID, X_CLIENT_SECRET, X_ACCESS_TOKEN, X_REFRESH_TOKEN')
        self.seed = hashlib.sha256('\0'.join((self.client_id, self.secret, access, refresh)).encode()).hexdigest()
        saved = read_json(self.path)
        self.tokens = saved if saved and saved.get('seed') == self.seed else {
            'seed': self.seed, 'access_token': access, 'refresh_token': refresh, 'expires_at': 0}
        if not all(self.tokens.get(k) for k in ('access_token', 'refresh_token')):
            raise XError('Неполный журнал токенов X; нужна повторная авторизация')

    def refresh(self):
        try:
            r = self.http.post(API+'/oauth2/token', auth=(self.client_id, self.secret),
                data={'grant_type':'refresh_token', 'refresh_token':self.tokens['refresh_token']},
                timeout=(10, 30), allow_redirects=False)
        except requests.RequestException:
            raise XError('Сетевой сбой обновления токена X; при invalid_grant авторизуйте заново', transient=True) from None
        if r.status_code != 200:
            raise self.http_error(r, 'OAuth refresh')
        try:
            d = r.json(); access = d['access_token']; ttl = int(d['expires_in'])
            refresh = d.get('refresh_token') or self.tokens['refresh_token']
            if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh or ttl <= 60:
                raise ValueError()
            new = {'seed':self.seed, 'access_token':access, 'refresh_token':refresh,
                   'expires_at':time.time()+ttl, 'scope':d.get('scope', self.tokens.get('scope'))}
        except (ValueError, KeyError, TypeError):
            raise XError('Некорректный ответ OAuth; нужна повторная авторизация') from None
        # Save rotating refresh token before further network activity.
        atomic_json(self.path, new)
        self.tokens = new
        LOG.info('X: токен обновлён и сохранён')

    @staticmethod
    def http_error(r, operation):
        status = r.status_code
        hint = {400:'параметры запроса или OAuth; проверьте настройки',401:'повторная авторизация',
                402:'проверьте баланс X API',403:'проверьте разрешения/баланс; для медиа нужен media.write',
                429:'лимит API'}.get(status, 'отказ API')
        delay = 300
        try:
            delay = max(delay, int(r.headers.get('Retry-After', '0')), int(r.headers.get('x-rate-limit-reset','0'))-int(time.time()))
        except (ValueError, TypeError):
            pass
        return XError(f'{operation}: HTTP {status}; {hint}', transient=(status == 429 or status >= 500), delay=delay)

    def ensure_token(self, media=False):
        if float(self.tokens.get('expires_at', 0)) <= time.time()+60:
            self.refresh()
        scope = self.tokens.get('scope')
        if isinstance(scope, str):
            missing = ({'tweet.read','tweet.write','users.read'} | ({'media.write'} if media else set())) - set(scope.split())
            if missing:
                raise XError('Нет разрешений X: '+', '.join(sorted(missing))+'; запустите x_authorize.py')

    def request(self, method, path, *, publishing=False, empty_ok=False, **kwargs):
        # Never retry a potentially accepted POST /tweets after transport errors or 5xx.
        self.ensure_token()
        for attempt in range(2):
            try:
                r = self.http.request(method, API+path, headers={'Authorization':'Bearer '+self.tokens['access_token']},
                                      timeout=(10, 60), allow_redirects=False, **kwargs)
            except requests.RequestException:
                cls = XUncertain if publishing else XError
                raise cls('Сетевой сбой X; результат отправки не подтверждён', transient=not publishing) from None
            if r.status_code == 401 and attempt == 0:
                self.refresh(); continue
            if not 200 <= r.status_code < 300:
                if publishing and (r.status_code >= 500 or r.status_code == 408 or 300 <= r.status_code < 400):
                    raise XUncertain(f'Создание поста: неопределённый HTTP {r.status_code}')
                raise self.http_error(r, path.split('/')[-1])
            if empty_ok and not r.content:
                return {}
            try:
                data = r.json()
                if not isinstance(data, dict) or data.get('errors'):
                    raise ValueError()
                return data
            except (ValueError, TypeError):
                cls = XUncertain if publishing else XError
                raise cls('X: неполный ответ API') from None
        raise XError('Не удалось обновить авторизацию X')

    @staticmethod
    def media_id(response):
        try:
            mid = str(response['data']['id'])
            if not mid.isascii() or not mid.isdecimal(): raise ValueError()
            return mid
        except (KeyError, TypeError, ValueError):
            raise XError('X: API не вернул ID медиа') from None

    def upload(self, path, kind):
        self.ensure_token(media=True)
        mime = 'video/mp4' if kind == 'video' else 'image/jpeg'
        category = 'tweet_video' if kind == 'video' else 'tweet_image'
        mid = self.media_id(self.request('POST','/media/upload/initialize',json={
            'media_type':mime,'media_category':category,'total_bytes':path.stat().st_size}))
        with path.open('rb') as f:
            i = 0
            while chunk := f.read(4*1024*1024):
                self.request('POST',f'/media/upload/{mid}/append',data={'segment_index':str(i)},
                             files={'media':('chunk',chunk,'application/octet-stream')},empty_ok=True)
                i += 1
        result = self.request('POST',f'/media/upload/{mid}/finalize')
        if self.media_id(result) != mid:
            raise XError('X: ID медиа не совпадает после завершения загрузки')
        info = result['data'].get('processing_info')
        deadline = time.monotonic()+120
        while info is not None:
            state = info.get('state')
            if state == 'succeeded': break
            if state not in ('pending','in_progress'):
                raise XError('X: обработка медиа не удалась')
            delay = max(1, int(info.get('check_after_secs', 5)))
            if time.monotonic()+delay >= deadline:
                raise XError('X: медиа ещё обрабатывается; очередь сохранена', transient=True)
            time.sleep(delay)
            result = self.request('GET','/media/upload',params={'command':'STATUS','media_id':mid})
            if self.media_id(result) != mid or not result['data'].get('processing_info'):
                raise XError('X: статус обработки медиа не подтверждён')
            info = result['data']['processing_info']
        return mid

    def publish(self, text, media_ids):
        payload = {}
        if text: payload['text'] = text
        if media_ids: payload['media'] = {'media_ids':media_ids}
        if not payload: raise XError('Пустой пост X')
        result = self.request('POST','/tweets',publishing=True,json=payload)
        try:
            mid = str(result['data']['id'])
            if not mid.isascii() or not mid.isdecimal(): raise ValueError()
            return mid
        except (KeyError, TypeError, ValueError):
            raise XUncertain('X: ID созданного поста не подтверждён') from None

class XQueue:
    def __init__(self, directory, source_id):
        self.path = Path(directory)/'last_x_id.json'
        self.source_id = int(source_id)
        self.limit = env_int('X_DAILY_LIMIT',5,0,100)
        self.max_video = env_int('X_MAX_VIDEO_MB',100,1,512)*1_000_000
        self.max_seconds = env_int('X_MAX_VIDEO_SECONDS',140,1,1200)
        self.data = read_json(self.path)
        if self.data is not None:
            if self.data.get('source_id') != self.source_id or type(self.data.get('last_id')) is not int:
                raise XError('Источник/журнал X изменён; требуется ручная проверка')
            if not isinstance(self.data.get('attempts',0), int) or self.data.get('attempts',0)<0:
                raise XError('Некорректный счётчик X')

    def save(self): atomic_json(self.path,self.data)
    def initialize(self, newest):
        if self.data is None:
            self.data = {'source_id':self.source_id,'last_id':int(newest),'attempts':0}
            self.save()
            LOG.info('X: новая очередь, старт после Telegram ID %d (без истории)', newest)
    def advance(self, mid, post_id=None):
        new = dict(self.data, last_id=int(mid))
        new.pop('pending',None); new.pop('retry_after',None)
        if post_id: new['last_post_id'] = post_id
        atomic_json(self.path,new)
        self.data = new
    def reserve(self, mid, kind):
        self.data['pending'] = {'last_id':int(mid),'kind':kind}; self.save()
    def manual(self, action):
        if not action:
            if self.data.pop('applied_action',None) is not None: self.save()
            return
        if self.data.get('applied_action') == action: return
        cmd, sep, mid = action.partition(':')
        pending = self.data.get('pending') or {}
        if not sep or cmd not in ('confirm','retry','skip') or not mid.isdecimal() or int(mid)!=pending.get('last_id'):
            raise XError('X_PENDING_ACTION: нужен confirm/retry/skip:ID текущего pending')
        if cmd == 'confirm' and pending.get('kind') != 'uncertain':
            raise XError('confirm допустим только после проверки неопределённой отправки')
        self.data['applied_action']=action
        if cmd in ('confirm','skip'): self.advance(int(mid))
        else:
            self.data.pop('pending',None); self.data.pop('retry_after',None); self.save()
        LOG.info('X: применено ручное действие %s; удалите X_PENDING_ACTION',cmd)
    def budget(self):
        today = datetime.now(timezone.utc).date().isoformat()
        if self.data.get('day') != today:
            self.data.update(day=today, attempts=0); self.save()
        return self.data['attempts'] < self.limit
    def attempt(self):
        if not self.budget(): raise XError('Лимит попыток X исчерпан')
        self.data['attempts'] += 1; self.save()
    def ready(self):
        return not self.data.get('pending') and float(self.data.get('retry_after',0)) <= time.time() and self.budget()
    def failure(self, mid, exc):
        if isinstance(exc,XUncertain):
            self.reserve(mid,'uncertain')
        elif isinstance(exc,XError) and exc.transient:
            self.data.pop('pending',None); self.data['retry_after']=time.time()+exc.delay; self.save()
        elif not isinstance(exc,XError) and (self.data.get('pending') or {}).get('kind') == 'uncertain':
            # Unexpected error after reserving post creation: never auto-repeat.
            pass
        else:
            self.reserve(mid,'rejected')
        LOG.error('X: Telegram ID %d, %s; остальные площадки работают',mid,str(exc) if isinstance(exc,XError) else type(exc).__name__)

async def thread_call(fn,*args,**kwargs):
    # Do not delete temporary media or close the client during an in-flight request.
    task=asyncio.create_task(asyncio.to_thread(fn,*args,**kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try: await task
        except Exception: pass
        raise

async def scan(queue, client, tg, source, pipeline):
    if not queue.ready(): return
    async for batch in pipeline.stream_batches(tg.iter_messages(source,min_id=queue.data['last_id'],reverse=True)):
        if any(m.date > datetime.now(timezone.utc)-timedelta(seconds=pipeline.ALBUM_DELAY_SECONDS) for m in batch): return
        mid=int(batch[-1].id)
        if mid<=queue.data['last_id']: continue
        try:
            reason=pipeline.skipped_batch_reason(batch)
            if reason:
                queue.advance(mid); LOG.info('X: ID %d пропущен (%s)',mid,reason); continue
            text=shorten('\n\n'.join(filter(None,(pipeline.telegram_text(m) for m in batch))))
            media=pipeline.media_messages(batch)
            if not text and not media: queue.advance(mid); continue
            kinds=[pipeline.media_type(m) for m in media]
            if len(kinds)>4 or ('video' in kinds and len(kinds)!=1) or any(k not in ('image','video') for k in kinds):
                raise XError('X: максимум 4 фото или одно видео; альбом требует ручного решения')
            for msg,kind in zip(media,kinds):
                size=getattr(getattr(msg,'file',None),'size',None)
                if kind=='video' and isinstance(size,int) and size>queue.max_video:
                    raise XError('Исходное видео превышает локальный лимит X; файл не скачан')
            if not queue.budget(): return
            queue.attempt()
            await thread_call(client.ensure_token,bool(media))
            with tempfile.TemporaryDirectory(prefix='tg_x_') as tmp:
                files=await pipeline.download_once(tg,batch,Path(tmp)) if media else {}
                paths=[]
                for msg,kind in zip(media,kinds):
                    path=files[msg.id]
                    if kind=='video':
                        path=video_media.upload_path(path)
                        _,_,duration=await thread_call(video_media.probe,path)
                        if path.stat().st_size>queue.max_video or duration>queue.max_seconds:
                            raise XError('Видео превышает настроенный локальный лимит X; файл не опубликован')
                    else: path=await thread_call(image_jpg,path)
                    paths.append((path,kind))
                ids=[]
                for path,kind in paths:
                    ids.append(await thread_call(client.upload,path,kind))
                # Record before POST. Any crash/cancellation leaves a manual checkpoint.
                queue.reserve(mid,'uncertain')
                post_id=await thread_call(client.publish,text,ids)
                queue.advance(mid,post_id)
                LOG.info('X: опубликовано Telegram ID %d; https://x.com/i/web/status/%s',mid,post_id)
        except Exception as exc:
            queue.failure(mid,exc); return
        # One paid batch per scan; prevents bursts and keeps memory bounded.
        return

async def run(tg,source,pipeline,once=False):
    try:
        queue=XQueue(pipeline.DATA_DIR,source.id)
        if queue.data is None:
            latest=await tg.get_messages(source,limit=1)
            queue.initialize(latest[0].id if latest else 0)
        queue.manual(os.getenv('X_PENDING_ACTION','').strip().lower())
        client=XClient(pipeline.DATA_DIR)
        LOG.info('X: включён, старт после ID %d; максимум %d попыток в сутки UTC',queue.data['last_id'],queue.limit)
        if queue.data.get('pending'):
            LOG.warning('X: очередь остановлена, ID %s (%s); проверьте --status / X_PENDING_ACTION',queue.data['pending']['last_id'],queue.data['pending']['kind'])
        try:
            while True:
                try: await scan(queue,client,tg,source,pipeline)
                except Exception as exc:
                    LOG.error('X: ошибка прохода (%s); очередь сохранена',type(exc).__name__)
                    # Disk/journal failure must not allow another paid attempt.
                    return
                if once: break
                await asyncio.sleep(pipeline.POLL_SECONDS)
        finally: client.http.close()
    except Exception as exc:
        LOG.error('X: отключён из-за ошибки настройки (%s); остальные площадки работают',str(exc) if isinstance(exc,XError) else type(exc).__name__)
