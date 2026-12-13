#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VK-история V16-MEM: карточка из 1–5 фото, фон из того же коллажа.

Использует класс VK из работающего tg_to_vk.py в той же папке.
Не запускает Telegram, MAX, VK Channel и сам автопостинг; ничего не изменяет в боте.

Установить Pillow: py -3.12 -m pip install pillow
Предпросмотр: py -3.12 test_vk_story_mobile_style.py --preview --post-id 34
Публикация: py -3.12 test_vk_story_mobile_style.py --publish --post-id 34

Важно: это графическая имитация мобильной карточки + кликабельная зона VK.
Сам нативный редактор ВК через публичный API не вызывается.
"""
from __future__ import annotations

import argparse
import colorsys
import hashlib
import logging
import requests
import importlib.util
import io
import json
import math
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

GROUP_ID_DEFAULT = 242330237
# 720p reduces peak render buffers by 56% on Deplexo 128 MiB.
# Keep 9:16 and scale all card sizes, fonts, shadows and VK click coordinates.
W, H = 720, 1280

def S(pixels):
    return max(1, round(pixels * W / 1080))

def reclaim_story_ram():
    """Release freed Pillow buffers to libc after a story attempt (Linux only).

    Pillow closes images, but glibc may retain large freed arenas and cause OOM
    on long-running 128-MiB workers. No change to checkpoints/API requests.
    """
    import gc
    gc.collect()
    if sys.platform.startswith('linux'):
        try:
            import ctypes
            libc = ctypes.CDLL('libc.so.6')
            libc.malloc_trim(0)
        except (OSError, AttributeError):
            pass

ROOT = Path(__file__).resolve().parent
MAX_STORY_PHOTOS = 5  # В ОДНОМ JPG-коллаже для ОДНОЙ истории; не пять отдельных историй.


class StoryPublishError(RuntimeError):
    """Контролируемая ошибка без URL, cookies, токенов и персональных данных."""


def safe_stage_error(stage, exc):
    """Сохраняем этап, тип сбоя и цифровой код API без текстов сторонних исключений."""
    response = getattr(exc, 'response', None)
    status = getattr(response, 'status_code', None)
    info = f'HTTP {status}' if isinstance(status, int) else type(exc).__name__
    # VK.method формирует RuntimeError "VK stories.save: ошибка 5: ...".
    m = re.search(r'VK [A-Za-z.]+: ошибка (\d{1,4}):', str(exc)) if isinstance(exc, RuntimeError) else None
    if m:
        info += f', VK API {m.group(1)}'
    return StoryPublishError(f'{stage}: {info}')



def log_story_ram(stage):
    """Логирует текущий RSS и максимум памяти процесса на Linux/Deplexo.

    VmHWM — пик процесса с момента запуска, не только текущей Истории.
    На Windows функция не делает ничего.
    """
    if os.getenv('VK_STORY_RAM_LOG', '1').strip() == '0':
        return
    try:
        data = Path('/proc/self/status').read_text(encoding='ascii')
        values = {}
        for line in data.splitlines():
            if line.startswith(('VmRSS:', 'VmHWM:')):
                name, rest = line.split(':', 1)
                values[name] = int(rest.strip().split()[0]) / 1024
        rss = values.get('VmRSS')
        peak = values.get('VmHWM')
        if rss is not None and peak is not None:
            logging.getLogger('tg_to_vk_max').info(
                'VK История RAM (%s): сейчас %.1f МиБ, пик процесса %.1f МиБ',
                stage, rss, peak)
    except (OSError, ValueError, IndexError):
        return

def load_vk():
    file = ROOT / 'tg_to_vk.py'
    if not file.is_file():
        raise RuntimeError('Положи тестовый файл рядом с рабочим tg_to_vk.py')
    spec = importlib.util.spec_from_file_location('vk_existing_for_story', file)
    if not spec or not spec.loader:
        raise RuntimeError('Не удалось загрузить tg_to_vk.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not hasattr(module, 'VK'):
        raise RuntimeError('В tg_to_vk.py отсутствует класс VK')
    return module.VK()


def get_post(vk, group_id, post_id):
    owner = -abs(group_id)
    response = vk.method('wall.getById', posts=f'{owner}_{post_id}')
    if isinstance(response, list):
        posts = response
    elif isinstance(response, dict):
        posts = response.get('items', [])
    else:
        posts = []
    if not posts or not isinstance(posts[0], dict):
        raise RuntimeError('Пост не найден или недоступен через wall.getById')
    post = posts[0]
    if int(post.get('owner_id', 0)) != owner or int(post.get('id', 0)) != post_id:
        raise RuntimeError('ВК вернул другую запись; тест прерван')
    return post


def headline(post):
    """Первая содержательная строка оригинальной записи, без придуманного анонса.

    В отличие от прежнего теста, не добавляем заголовок от себя и не заменяем
    текст фразами «Читайте публикацию». Две строки на карточке оформляются позже.
    """
    raw = str(post.get('text') or '').strip()
    # Пустые строки Telegram часто содержат U+2800 (пустой символ Брайля).
    for original_line in re.split(r'[\r\n\u2800]+', raw):
        original_line = original_line.strip()
        if not original_line:
            continue
        if re.match(r'^(?:https?://|\[?подписывайся\b|#)', original_line, re.I):
            continue
        line = re.sub(r'\[([^\]]+)\]\(https?://[^)]+\)', r'\1', original_line)
        line = re.sub(r'^[#*`_\s]+|[#*`_\s]+$', '', line).strip()
        line = re.sub(r'\s+', ' ', line)
        if line and not line.startswith(('https://', 'http://')):
            return line
    return 'Публикация сообщества'


def photo_urls(post):
    attachments = post.get('attachments') or []
    if not isinstance(attachments, list):
        attachments = []
    all_urls = []
    for attachment in attachments:
        if not isinstance(attachment, dict) or attachment.get('type') != 'photo':
            continue
        obj = attachment.get('photo') or {}
        sizes = obj.get('sizes') or []
        valid = [s for s in sizes if isinstance(s, dict) and isinstance(s.get('url'), str)]
        if valid:
            chosen = max(valid, key=lambda s: (int(s.get('width') or 0)*int(s.get('height') or 0)))
            all_urls.append(chosen['url'])
        if len(all_urls) == MAX_STORY_PHOTOS:
            break
    if not all_urls:
        # Некоторые записи являются репостами — вложения находятся в copy_history.
        for item in post.get('copy_history') or []:
            all_urls = photo_urls(item)
            if all_urls:
                break
    return all_urls


def fetch_photo(vk, url):
    """Загружает фото VK в уменьшенном размере, чтобы не исчерпать 128 МиБ RAM.

    Для карточки 720p достаточно исходного 720x720. JPEG декодируется
    в уменьшенном виде через draft, если это позволяет формат.
    """
    from PIL import Image
    if urlsplit(url).scheme != 'https':
        raise RuntimeError('ВК вернул ссылку на фотографию без HTTPS')
    with vk.http.get(url, stream=True, timeout=(15, 35)) as resp:
        resp.raise_for_status()
        content_type = resp.headers.get('Content-Type', '').lower()
        if not content_type.startswith('image/'):
            raise RuntimeError('VK CDN вернул не изображение')
        data = bytearray()
        for chunk in resp.iter_content(65536):
            data.extend(chunk)
            if len(data) > 15_000_000:
                raise RuntimeError('Изображение слишком велико')
    try:
        with Image.open(io.BytesIO(data)) as source:
            source.draft('RGB', (720, 720))
            source.thumbnail((720, 720), Image.Resampling.LANCZOS)
            return source.convert('RGB')
    except Exception as e:
        raise RuntimeError('Не удалось обработать фотографию VK') from e



def load_telegram_photo(path):
    """Строит карточку из оригинала Telegram, не обращаясь к CDN ВКонтакте.

    После успешного wall.post файл уже скачан из исходного канала; использование
    локального JPG/PNG исключает повторный запрос к фото-серверам ВК.
    """
    from PIL import Image, ImageOps
    path = Path(path)
    if not path.is_file():
        raise RuntimeError('Локальная фотография Telegram не найдена')
    if path.stat().st_size > 30 * 1024 * 1024:
        raise RuntimeError('Локальная фотография Telegram больше 30 МБ')
    with Image.open(path) as source:
        if source.format not in ('JPEG', 'PNG', 'WEBP'):
            raise RuntimeError('Неподдерживаемый формат фотографии Telegram')
        # PNG/WEBP have no predictable JPEG-style draft decoding. Opening
        # enormous images can kill a 128-MiB worker before Python catches OOM.
        if source.format != 'JPEG' and source.width * source.height > 10_000_000:
            raise StoryPublishError('Фото PNG/WEBP слишком большое для 128 МиБ; История не отправлена')
        # Сначала уменьшаем размер исходного JPEG, пока он ещё может
        # использовать JPEG DCT draft/decode (экономит десятки МиБ).
        # Потом применяем EXIF-ориентацию к уже маленькому изображению.
        source.draft('RGB', (720, 720))
        source.thumbnail((720, 720), Image.Resampling.LANCZOS)
        obj = ImageOps.exif_transpose(source)
        try:
            if obj.mode == 'RGB':
                # exif_transpose создаёт независимый объект: возвращаем без копии.
                return obj
            rgb = obj.convert('RGB')
            obj.close()
            return rgb
        except BaseException:
            obj.close()
            raise

def font(size, weight='regular'):
    """Выбирает установленный шрифт, близкий к системному iOS.

    Не распространяет шрифты Apple или VK: файл используется лишь если
    он уже есть на компьютере пользователя.

    Можно задать путь через VK_STORY_FONT_PATH или положить собственные
    шрифты в подпапку fonts (см. README).
    """
    from PIL import ImageFont
    if weight not in {'regular', 'medium', 'semibold'}:
        raise ValueError('Некорректное начертание шрифта')

    custom = os.getenv('VK_STORY_FONT_PATH', '').strip().strip('"')
    if custom:
        p = Path(custom)
        if not p.is_file():
            raise RuntimeError('VK_STORY_FONT_PATH указывает на отсутствующий файл')
        return ImageFont.truetype(str(p), size)

    regular = [
        ROOT/'fonts'/'SF-Pro-Text-Regular.otf',
        ROOT/'fonts'/'SF-Pro-Text-Regular.ttf',
        ROOT/'fonts'/'Inter-Regular.ttf',
        ROOT/'fonts'/'VK-Sans-Text-Regular.ttf',
        Path('C:/Windows/Fonts/SegUIVar.ttf'),
        Path('C:/Windows/Fonts/SegoeUI-VF.ttf'),
        Path('C:/Windows/Fonts/segoeui.ttf'),
        Path('C:/Windows/Fonts/arial.ttf'),
        Path('/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf'),
        Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'),
    ]
    medium = [
        ROOT/'fonts'/'SF-Pro-Text-Medium.otf',
        ROOT/'fonts'/'SF-Pro-Text-Medium.ttf',
        ROOT/'fonts'/'Inter-Medium.ttf',
        ROOT/'fonts'/'VK-Sans-Text-Medium.ttf',
        Path('C:/Windows/Fonts/SegUIVar.ttf'),
        Path('C:/Windows/Fonts/SegoeUI-VF.ttf'),
        Path('C:/Windows/Fonts/seguisb.ttf'),
        Path('C:/Windows/Fonts/segoeui.ttf'),
        Path('C:/Windows/Fonts/arial.ttf'),
        Path('/usr/share/fonts/truetype/noto/NotoSans-Medium.ttf'),
    ]
    semibold = [
        ROOT/'fonts'/'SF-Pro-Text-Semibold.otf',
        ROOT/'fonts'/'SF-Pro-Text-Semibold.ttf',
        ROOT/'fonts'/'Inter-SemiBold.ttf',
        ROOT/'fonts'/'VK-Sans-Text-Semibold.ttf',
        Path('C:/Windows/Fonts/SegUIVar.ttf'),
        Path('C:/Windows/Fonts/SegoeUI-VF.ttf'),
        Path('C:/Windows/Fonts/seguisb.ttf'),
        Path('C:/Windows/Fonts/arialbd.ttf'),
        Path('/usr/share/fonts/truetype/noto/NotoSans-SemiBold.ttf'),
    ]
    choices = {'regular':regular,'medium':medium,'semibold':semibold}[weight]
    for p in choices+regular:
        if p.is_file():
            return ImageFont.truetype(str(p), size)
    return ImageFont.load_default()


def draw_wrapped(draw, text, max_width, max_lines, fnt):
    """Переносит текст без выхода за границы; добавляет многоточие при обрезке."""
    words = re.sub(r'\s+', ' ', str(text or '').strip()).split(' ')
    words = [w for w in words if w]
    if not words:
        return ['Публикация сообщества']
    lines, line = [], ''
    for index, word in enumerate(words):
        candidate = (line + ' ' + word).strip()
        if draw.textlength(candidate, font=fnt) <= max_width:
            line = candidate
            continue
        if line:
            lines.append(line)
            line = ''
        if len(lines) == max_lines:
            break
        while word and draw.textlength(word, font=fnt) > max_width:
            word = word[:-1]
        line = word
    if line and len(lines) < max_lines:
        lines.append(line)
    if not lines:
        return ['…']
    is_cut = ' '.join(lines).strip() != ' '.join(words).strip()
    if is_cut:
        last = lines[-1]
        while last and draw.textlength(last.rstrip(' .') + '…', font=fnt) > max_width:
            last = last[:-1]
        lines[-1] = last.rstrip(' .') + '…'
    return lines


def extract_post_palette(images):
    """Определить 1–2 оттенка по САМЫМ ЗАМЕТНЫМ цветам первых двух фото.

    Пиксели космоса часто почти чёрные, а звёзды почти белые. Исключаем их
    из цветовой статистики, чтобы синяя туманность не дала серый фон.
    Для чёрно-белых публикаций возвращаем None.

    Возвращает (primary_rgb, secondary_rgb | None, цветовой_коэффициент)
    с каналами RGB, нормированными от 0 до 1.
    """
    from PIL import Image, ImageOps
    if not images:
        return None

    bins = 24                         # шаг тона = 15 градусов
    histogram = [0.0] * bins
    vectors = [(0.0, 0.0, 0.0)] * bins   # сумма cos, sin, веса для каждого сегмента
    colorful = 0
    tested = 0
    sat_sum = 0.0
    for img in images[:2]:
        if img is None:
            continue
        # Палитра берётся из видимой части каждого изображения в карточке:
        thumb = ImageOps.fit(img.convert('RGB'), (88, 88),
                             method=Image.Resampling.BILINEAR,
                             centering=(0.5, 0.5))
        for r, g, b in thumb.getdata():
            tested += 1
            vmax = max(r, g, b) / 255.0
            vmin = min(r, g, b) / 255.0
            saturation = (vmax - vmin) / vmax if vmax else 0.0
            # Тусклые космические области и белые звёзды игнорируем.
            if vmax < 0.14 or saturation < 0.18 or (vmax > 0.94 and saturation < 0.26):
                continue
            hue, _, _ = colorsys.rgb_to_hsv(r/255.0, g/255.0, b/255.0)
            bucket = min(bins-1, int(hue * bins))
            weight = (saturation**1.6) * (0.45 + 0.55*min(1.0, vmax/0.58))
            colorful += 1
            sat_sum += saturation
            histogram[bucket] += weight
            ox, oy, ow = vectors[bucket]
            angle = 2 * math.pi * hue
            vectors[bucket] = (ox + weight*math.cos(angle),
                               oy + weight*math.sin(angle), ow + weight)

    if not tested or colorful/tested < 0.032 or max(histogram, default=0) < 1.2:
        return None

    # Сглаживание соседних цветовых корзин, иначе близкие оттенки дают пики.
    scores = [histogram[i] + .48*(histogram[(i-1)%bins] + histogram[(i+1)%bins])
              for i in range(bins)]
    primary = max(range(bins), key=lambda i: scores[i])

    def mean_color(bucket):
        cx = cy = wt = 0.0
        for shift in (-2, -1, 0, 1, 2):
            i = (bucket + shift) % bins
            x, y, w = vectors[i]
            factor = 1.0 if abs(shift) <= 1 else 0.35
            cx += x*factor
            cy += y*factor
            wt += w*factor
        if wt <= 1e-9:
            return (0.65, 0.65, 0.65)
        hue = (math.atan2(cy, cx) / (2*math.pi)) % 1.0
        return colorsys.hsv_to_rgb(hue, 0.82, 1.0)

    secondary = None
    others = [i for i in range(bins)
              if min((i-primary)%bins, (primary-i)%bins) >= 4]
    if others:
        candidate = max(others, key=lambda i: scores[i])
        if scores[candidate] >= scores[primary]*.50:
            secondary = mean_color(candidate)

    # Чем больше цветных частей на фото, тем выразительнее фон.
    fraction = colorful/tested
    avg_sat = sat_sum/colorful
    intensity = min(0.90, max(0.56, 0.53 + 0.18*avg_sat + 0.65*fraction))
    return mean_color(primary), secondary, intensity


def build_background(images=None, layout_key=0):
    """Совместимость со старыми вызовами: фон из одной фотографии.

    В V16 основной путь построения фона идёт через уже готовый фотоколлаж
    (build_background_from_collage). Эту функцию оставляем как резервную.
    """
    from PIL import Image, ImageEnhance, ImageFilter, ImageOps
    sources = images or []
    if not sources:
        return Image.new('RGBA', (W, H), (40, 45, 51, 255))
    source = sources[int(layout_key) % len(sources)]
    small = ImageOps.fit(source.convert('RGB'), (270, 480),
                         method=Image.Resampling.BICUBIC,
                         centering=(0.5, 0.5))
    small = small.filter(ImageFilter.GaussianBlur(17))
    small = ImageEnhance.Color(small).enhance(0.72)
    small = ImageEnhance.Brightness(small).enhance(0.48)
    over = Image.new('RGBA', small.size, (0, 0, 0, 0))
    layer = over.load()
    for y in range(480):
        ny = y / 479
        for x in range(270):
            nx = x / 269
            edge = min(1., abs(nx - .5)*1.05 + abs(ny - .48)*.36)
            layer[x, y] = (5, 8, 12, int(10 + 49*edge))
    small = Image.alpha_composite(small.convert('RGBA'), over)
    return small.resize((W, H), Image.Resampling.BILINEAR)


def render_photo_collage(images, width, height, gutter=4):
    """Собирает фотоколлаж 1–5 снимков без текста и без подписи.

    Именно этот коллаж в V16 используется дважды:
    1) как чёткая верхняя часть карточки,
    2) как основа для размытого фонового изображения истории.
    """
    from PIL import Image, ImageOps
    images = list(images or [])[:MAX_STORY_PHOTOS]
    if not images:
        raise StoryPublishError('Создание коллажа: у записи нет фото')
    collage = Image.new('RGB', (width, height), (18, 18, 22))
    rects = collage_rects(len(images), width, height, gutter=gutter)
    for index, (pic, (x1, y1, x2, y2)) in enumerate(zip(images, rects), 1):
        tw, th = x2 - x1, y2 - y1
        if tw <= 0 or th <= 0:
            raise StoryPublishError('Создание коллажа: размеры плиток некорректны')
        # В обычном пути Telegram передаются пути к файлам. В памяти одновременно
        # находится только ОДНА уменьшенная фотография, а не все пять.
        own_image = isinstance(pic, (str, Path, os.PathLike))
        source = None
        try:
            if own_image:
                try:
                    source = load_telegram_photo(pic)
                except Exception as exc:
                    raise safe_stage_error(
                        f'Обработка фото Telegram {index}/{len(images)}', exc) from None
            else:
                source = pic
            # Keep the logo at the top-left of the whole photo, rather than
            # losing it when a wide or tall photo is cropped for a story.
            if own_image and os.getenv('IMAGE_LOGO_ENABLED', '1').strip() != '0':
                tile = ImageOps.pad(source if source.mode == 'RGB' else source.convert('RGB'),
                                    (tw, th), method=Image.Resampling.LANCZOS, color=(18, 18, 22))
            else:
                tile = ImageOps.fit(source if source.mode == 'RGB' else source.convert('RGB'),
                                (tw, th), method=Image.Resampling.LANCZOS,
                                centering=(0.5, 0.5))
            try:
                collage.paste(tile, (x1, y1))
            finally:
                tile.close()
        finally:
            if own_image and source is not None:
                source.close()
    return collage


def build_background_from_collage(collage):
    """Blur the SAME collage, now at 720p canvas, with bounded intermediates."""
    from PIL import Image, ImageEnhance, ImageFilter, ImageOps
    if collage is None:
        return Image.new('RGB', (W, H), (40, 45, 51))
    small_w, small_h = S(270), S(480)
    small = ImageOps.fit(collage, (small_w, small_h),
                         method=Image.Resampling.BICUBIC,
                         centering=(0.5, 0.5))
    try:
        blurred = small.filter(ImageFilter.GaussianBlur(S(17)))
    finally:
        small.close()
    try:
        colored = ImageEnhance.Color(blurred).enhance(0.78)
    finally:
        blurred.close()
    try:
        dimmed = ImageEnhance.Brightness(colored).enhance(0.52)
    finally:
        colored.close()
    over = Image.new('RGBA', dimmed.size, (0, 0, 0, 0))
    layer = over.load()
    for y in range(small_h):
        ny = y / max(1, small_h - 1)
        for x in range(small_w):
            nx = x / max(1, small_w - 1)
            edge = min(1.0, abs(nx - 0.5) * 1.00 + abs(ny - 0.48) * 0.34)
            layer[x, y] = (4, 6, 10, int(12 + 44 * edge))
    rgba = dimmed.convert('RGBA')
    dimmed.close()
    try:
        rgba.alpha_composite(over)
    finally:
        over.close()
    rgb = rgba.convert('RGB')
    rgba.close()
    try:
        return rgb.resize((W, H), Image.Resampling.BILINEAR)
    finally:
        rgb.close()


def collage_rects(count, width, height, gutter=4):
    """Не более пяти фото: плитки как в превью нативного репоста ВК."""
    count = max(1, min(MAX_STORY_PHOTOS, int(count)))
    w, h = width, height
    if count == 1:
        return [(0, 0, w, h)]
    if count == 2:
        a = w // 2
        return [(0, 0, a-gutter//2, h), (a+gutter//2, 0, w, h)]
    if count == 3:
        a, b = round(w * .59), h//2
        return [(0, 0, a-gutter//2, h),
                (a+gutter//2, 0, w, b-gutter//2),
                (a+gutter//2, b+gutter//2, w, h)]
    if count == 4:
        a, b = w//2, h//2
        return [(0,0,a-gutter//2,b-gutter//2),
                (a+gutter//2,0,w,b-gutter//2),
                (0,b+gutter//2,a-gutter//2,h),
                (a+gutter//2,b+gutter//2,w,h)]
    # Скриншот-образец: 2 крупные фотографии сверху, 3 миниатюры снизу.
    a, b = w//2, round(h * .73)
    return [(0,0,a-gutter//2,b-gutter//2),
            (a+gutter//2,0,w,b-gutter//2),
            (0,b+gutter//2,w//3-gutter//2,h),
            (w//3+gutter//2,b+gutter//2,2*w//3-gutter//2,h),
            (2*w//3+gutter//2,b+gutter//2,w,h)]


def story_position(layout_key, card_w, card_h):
    """Строгое центрирование карточки истории.

    Пользователь попросил убрать все варианты смещения и всегда ставить
    карточку ровно по центру кадра — и по горизонтали, и по вертикали.
    layout_key оставлен в сигнатуре для совместимости со старым кодом.
    """
    x = (W - card_w) // 2
    y = (H - card_h) // 2
    return x, y


def draw_repost_arrow(canvas, x, y):
    """Ровная стрелка репоста (похожа на значок VK), без шрифтов и arc().

    В v5 использовалась почти замкнутая окружность arc(45, 319), из-за чего
    у нижнего хвостика был лишний загиб. Здесь одна открытая U-образная
    кривая Безье и отдельный наконечник. Рисуем в 4x и уменьшаем для
    сглаживания, чтобы значок выглядел нормально и на телефоне.
    """
    from PIL import Image, ImageDraw

    scale = 4
    size = (S(44), S(38))
    icon = Image.new('RGBA', (44 * scale, 38 * scale), (0, 0, 0, 0))
    d = ImageDraw.Draw(icon)
    ink = (247, 247, 247, 255)

    def bezier(a, b, c, e, steps=28):
        points = []
        for i in range(steps + 1):
            t = i / steps
            u = 1 - t
            px = (u**3*a[0] + 3*u*u*t*b[0] + 3*u*t*t*c[0] + t**3*e[0])
            py = (u**3*a[1] + 3*u*u*t*b[1] + 3*u*t*t*c[1] + t**3*e[1])
            points.append((round(px * scale), round(py * scale)))
        return points

    # Открытая С-образная траектория: ровный горизонтальный нижний конец,
    # гладкий разворот слева, затем горизонтальная стрелка вправо.
    path = []
    path += bezier((29, 30), (18, 30), (8, 30), (8, 21))
    path += bezier((8, 21), (7, 12), (13, 9), (23, 9))[1:]
    path += bezier((23, 9), (25, 9), (27, 9), (31, 9))[1:]
    thickness = 6 * scale
    d.line(path, fill=ink, width=thickness, joint='curve')

    # Кончик нижнего хвоста — без крючка.
    r = thickness // 2
    tail_x, tail_y = path[0]
    d.ellipse((tail_x-r, tail_y-r, tail_x+r, tail_y+r), fill=ink)
    # Чистый треугольный наконечник, как в мобильном VK.
    d.polygon([(29*scale, 1*scale), (42*scale, 10*scale),
               (29*scale, 19*scale)], fill=ink)

    original_icon = icon
    icon = icon.resize(size, Image.Resampling.LANCZOS)
    original_icon.close()
    # RGB-карточка: прозрачный значок накладываем через альфа-маску.
    if canvas.mode == 'RGBA':
        canvas.alpha_composite(icon, (int(x), int(y)))
    else:
        canvas.paste(icon.convert('RGB'), (int(x), int(y)), icon.getchannel('A'))
    icon.close()


def make_story(images, text, output, layout_key=None):
    """Создаёт ОДНУ фото-историю с коллажем 1–5 снимков и кликабельной карточкой.

    Верхнюю панель историй VK рисует клиент приложения, поэтому в JPG не дублируем.
    layout_key=post_id делает позицию устойчивой при повторном запуске.
    """
    from PIL import Image, ImageDraw, ImageFilter, ImageOps
    images = list(images or [])[:MAX_STORY_PHOTOS]
    if not images:
        raise StoryPublishError('Создание карточки: у записи нет фото')
    if layout_key is None:
        layout_key = int.from_bytes(hashlib.sha256(str(text).encode('utf-8')).digest()[:4], 'big')

    card_w = S(840)
    count = len(images)
    image_h = S({1: 650, 2: 465, 3: 565, 4: 550, 5: 550}[count])
    photo_collage = render_photo_collage(images, card_w, image_h)
    base = build_background_from_collage(photo_collage)
    margin_x = S(34)
    corner = S(38)
    caption_bg = (25, 26, 29)
    meta_font = font(S(33), 'regular')
    measure = ImageDraw.Draw(Image.new('RGB', (10, 10)))
    title_font = font(S(36), 'regular')
    available = card_w - margin_x * 2
    if measure.textlength(text, font=title_font) <= available * 1.12:
        while measure.textlength(text, font=title_font) > available:
            current = getattr(title_font, 'size', S(36))
            if current <= S(32):
                break
            title_font = font(current - 1, 'regular')
    lines = draw_wrapped(measure, text, available, 2, title_font)
    caption_h = S(185 if len(lines) == 1 else 218)
    card_h = image_h + caption_h
    card_x, card_y = story_position(layout_key, card_w, card_h)
    bbox = (card_x, card_y, card_x + card_w, card_y + card_h)

    # Та же мягкая тень, но храним только альфа-маску (L), не RGBA.
    # Это убирает временный полноэкранный RGBA слой из памяти.
    shadow_scale = 4
    shadow = Image.new('L', (W//shadow_scale, H//shadow_scale), 0)
    sh = ImageDraw.Draw(shadow)
    sh.rounded_rectangle((card_x//shadow_scale,(card_y+S(10))//shadow_scale,
                          (card_x+card_w)//shadow_scale,
                          (card_y+card_h+S(18))//shadow_scale),
                         radius=corner//shadow_scale, fill=98)
    softened = shadow.filter(ImageFilter.GaussianBlur(S(28)/shadow_scale))
    mask_shadow = softened.resize((W, H), Image.Resampling.BILINEAR)
    base.paste((0, 0, 0), (0, 0, W, H), mask_shadow)
    mask_shadow.close()
    softened.close()
    shadow.close()
    del sh

    # Карточке не нужен RGBA-буфер, скруглённые края наносим маской.
    card = Image.new('RGB', (card_w, card_h), caption_bg)
    draw = ImageDraw.Draw(card)
    card.paste(photo_collage, (0, 0))
    photo_collage.close()
    draw.rectangle((0,image_h,card_w,card_h), fill=caption_bg)
    meta_y = image_h + S(17)
    draw_repost_arrow(card, margin_x, meta_y+S(1))
    draw.text((margin_x+S(49),meta_y),'Пост: Космос на ладони',
              font=meta_font,fill=(239,239,239))
    ty = image_h + S(76)
    for line in lines:
        draw.text((margin_x,ty),line,font=title_font,fill=(245,245,245))
        ty += S(48)
    mask = Image.new('L', (card_w,card_h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0,0,card_w,card_h),radius=corner,fill=255)
    base.paste(card, (card_x, card_y), mask)
    mask.close()
    card.close()
    base.save(output, format='JPEG', quality=91, optimize=True, progressive=False, subsampling=2)
    base.close()
    return bbox


def get_upload_url(vk, group_id, post_id, card_bbox, *, fallback=False):
    x1,y1,x2,y2 = card_bbox
    sticker = {
        'original_width': W, 'original_height': H,
        'clickable_stickers':[{
            'id': 1, 'type': 'post', 'style':'transparent',
            'post_owner_id': -abs(group_id), 'post_id': post_id,
            'clickable_area':[
                {'x':x1,'y':y1}, {'x':x2,'y':y1},
                {'x':x2,'y':y2}, {'x':x1,'y':y2},
            ],
        }],
    }
    params = dict(group_id=abs(group_id), add_to_news=1)
    if fallback:
        # Документированный вариант VK: видимая кнопка вместо прозрачного стикера.
        params.update(link_text='open', link_url=f'https://vk.com/wall-{abs(group_id)}_{post_id}')
    else:
        params['clickable_stickers'] = json.dumps(sticker, ensure_ascii=False, separators=(',', ':'))
    result = vk.method('stories.getPhotoUploadServer', **params)
    url = result.get('upload_url','') if isinstance(result,dict) else ''
    if not isinstance(url,str) or urlsplit(url).scheme != 'https':
        raise RuntimeError('ВК не вернул безопасный адрес загрузки истории')
    return url


def publish(vk, url, jpg_path):
    with jpg_path.open('rb') as f:
        response = vk.http.post(url, files={'file':('vk_story.jpg',f,'image/jpeg')}, timeout=(15,60))
    response.raise_for_status()
    result = response.json()
    if 'error' in result:
        er = result.get('error') or {}
        raise RuntimeError('Ошибка загрузки VK: '+str(er.get('error_code','?')))
    value = result.get('response',result)
    upload = value.get('upload_result') if isinstance(value,dict) else ''
    if not isinstance(upload,str) or not upload:
        raise RuntimeError('VK не вернул upload_result')
    return vk.method('stories.save',upload_results=upload)


def publish_wall_story(vk, group_id, post_id, *, before_save=None,
                       source_paths=None, source_text=None):
    """Публикует историю с 1–5 фото; предпочтительно использует локальные фото Telegram.

    При переданных source_paths НЕ обращается к wall.getById или фото-CDN ВК.
    Старый способ сохранён для самостоятельного тестового запуска.
    """
    import tempfile
    photos = []
    log_story_ram('до')
    try:
        if source_paths is not None:
            paths = list(source_paths)[:MAX_STORY_PHOTOS]
            if not paths:
                raise StoryPublishError('Источник Telegram: нет фотографий для истории')
            if source_text is None:
                raise StoryPublishError('Источник Telegram: нет текста для карточки')
            story_headline = headline({'text': source_text})
            # Загружаем из файлов по одной фотографии непосредственно в коллаж.
            # Проверка формата/размера/EXIF остаётся в load_telegram_photo().
            photos = paths
        else:
            # Резервный способ для ручного теста: исторический режим V13/V14.
            try:
                post = get_post(vk, group_id, post_id)
            except Exception as exc:
                raise safe_stage_error('Чтение записи wall.getById', exc) from None
            urls = photo_urls(post)
            if not urls:
                raise StoryPublishError('Чтение записи: у записи ВК нет фотографий')
            story_headline = headline(post)
            for index, url in enumerate(urls, 1):
                try:
                    photos.append(fetch_photo(vk, url))
                except Exception as exc:
                    raise safe_stage_error(
                        f'Скачивание фото ВК {index}/{len(urls)}', exc) from None
        with tempfile.TemporaryDirectory(prefix='vk_story_card_') as work:
            story_file = Path(work)/'vk_story.jpg'
            try:
                bounds = make_story(photos, story_headline, story_file, layout_key=post_id)
            except StoryPublishError:
                raise
            except Exception as exc:
                raise safe_stage_error('Создание JPG-коллажа', exc) from None
            logger = logging.getLogger('tg_to_vk_max')
            # Повторяем только явный отказ загрузки code=1, до stories.save.
            # При HTTP, тайм-ауте, авторизации или неоднозначном ответе — без повтора.
            for fallback in (False, True):
                try:
                    upload_url = get_upload_url(vk, group_id, post_id, bounds, fallback=fallback)
                except Exception as exc:
                    raise safe_stage_error('Получение адреса stories.getPhotoUploadServer', exc) from None
                try:
                    with story_file.open('rb') as fh:
                        resp = vk.http.post(upload_url,
                            files={'file':('vk_story.jpg', fh,'image/jpeg')},
                            timeout=(15,60), allow_redirects=False)
                        status = getattr(resp, 'status_code', 200)
                        if hasattr(vk, 'check_upload_status'):
                            vk.check_upload_status(status)
                        if not 200 <= status < 300:
                            raise StoryPublishError(f'HTTP {status}')
                        resp.raise_for_status()
                        payload = resp.json()
                except StoryPublishError:
                    raise
                except Exception as exc:
                    raise safe_stage_error('Отправка JPG на сервер историй', exc) from None
                item = payload.get('response', payload) if isinstance(payload, dict) else None
                err = (payload.get('error') or (item.get('error') if isinstance(item, dict) else None)) if isinstance(payload, dict) else None
                code = err.get('error_code') if isinstance(err, dict) else None
                if code is None and isinstance(item, dict):
                    code = item.get('error_code')
                if code == '1':
                    code = 1
                upload_result = item.get('upload_result') if isinstance(item, dict) else None
                if code == 1 and not fallback and not upload_result:
                    logger.warning('VK История: стикер/JPG отклонён (код 1); одна резервная попытка со ссылкой «Открыть»')
                    continue
                if err or code or not isinstance(payload, dict):
                    msg = f' (код {code})' if isinstance(code, int) else ''
                    raise StoryPublishError('Загрузка истории: сервер ВК отклонил JPG'+msg)
                if not isinstance(upload_result, str) or not upload_result:
                    raise StoryPublishError('Загрузка истории: отсутствует upload_result')
                logger.info('VK История: JPG %dx%d, %d КБ; способ: %s', W, H,
                            story_file.stat().st_size // 1024, 'кнопка' if fallback else 'стикер')
                break
            if before_save is not None:
                # Здесь намеренно ставим pending ДО stories.save, защищаясь от дублей.
                before_save()
            try:
                return vk.method('stories.save', upload_results=upload_result)
            except Exception as exc:
                raise safe_stage_error('Сохранение истории stories.save (проверь pending)', exc) from None
    finally:
        for photo in photos:
            if not isinstance(photo, (str, Path, os.PathLike)):
                photo.close()
        reclaim_story_ram()
        log_story_ram('после')


def main():
    arg = argparse.ArgumentParser(description='История ВК с карточкой в стиле мобильного репоста')
    mode = arg.add_mutually_exclusive_group(required=True)
    mode.add_argument('--preview',action='store_true',help='Создать JPG без публикации')
    mode.add_argument('--publish',action='store_true',help='Опубликовать историю после подтверждения')
    arg.add_argument('--post-id',type=int,default=34)
    arg.add_argument('--group-id',type=int,default=GROUP_ID_DEFAULT)
    args = arg.parse_args()
    if args.post_id<=0 or args.group_id==0:
        arg.error('Некорректный ID')
    print(f'Тестовая запись: https://vk.ru/wall-{abs(args.group_id)}_{args.post_id}')
    vk=load_vk()
    print('Читаю запись и фотографии из ВК ...')
    post=get_post(vk,args.group_id,args.post_id)
    urls=photo_urls(post)
    if not urls:
        raise RuntimeError('В посте нет фотографий. Выбери пост с фотографиями.')
    photos=[fetch_photo(vk,url) for url in urls]
    title=headline(post)
    path=ROOT/'vk_story_preview.jpg'
    bbox=make_story(photos,title,path,layout_key=args.post_id)
    print('Предпросмотр сохранён:',path)
    if args.preview:
        print('Публикации не было. Открой JPG и проверь оформление.')
        return
    print('Проверяю сервер загрузки историй ВК ...')
    url=get_upload_url(vk,args.group_id,args.post_id,bbox)
    answer=input('Опубликовать ОДНУ тестовую историю? Напиши ДА: ').strip()
    if answer!='ДА':
        print('Отменено. История не опубликована.')
        return
    res=publish(vk,url,path)
    print('ВК подтвердил сохранение истории.')
    if isinstance(res,list):
        for item in res:
            if isinstance(item,dict) and item.get('id'):
                print('ID истории:',item['id'])
    print('Проверь на телефоне внешний вид и открытие записи при нажатии на карточку.')


if __name__=='__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('\nОстановлено пользователем.')
    except Exception as e:
        # Не выводить traceback HTTP URL или токены.
        import requests
        if isinstance(e,requests.exceptions.RequestException):
            print('Ошибка сети при обращении к VK:',type(e).__name__)
        else:
            message=str(e)
            # Не печатать возможные URL, токены или cookie из чужих исключений.
            message=re.sub(r'https?://\S+','[адрес скрыт]',message)
            message=re.sub(r'(?i)(access_token|remixsid|cookie)\s*[=:]\s*\S+',r'\1=[скрыто]',message)
            print('Ошибка:',message[:350])
        sys.exit(1)
