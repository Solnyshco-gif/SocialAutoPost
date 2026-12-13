"""Shared, bounded-memory image branding for Telegram, VK and MAX."""
from __future__ import annotations

import os
import warnings
import threading
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageOps

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    pass  # HEIC/HEIF support is installed in the Docker image.

ROOT = Path(__file__).resolve().parent
LOGO = ROOT / 'channel_logo.png'
PHOTO_MIMES = frozenset({'image/jpeg', 'image/jpg', 'image/png', 'image/webp',
    'image/bmp', 'image/x-ms-bmp', 'image/tiff', 'image/heic', 'image/heif', 'image/avif', 'image/gif'})
PHOTO_SUFFIXES = frozenset({'.jpg', '.jpeg', '.png', '.webp', '.bmp', '.tif', '.tiff', '.heic', '.heif', '.avif', '.gif'})
MAX_PIXELS = 40_000_000
MAX_SIDE = 1920
MAX_OTHER_PIXELS = 10_000_000
_RENDER_LOCK = threading.Lock()
LOGO_RATIO = 0.20  # fraction of the shorter side
MARGIN_RATIO = 0.04
BACKGROUND = (12, 12, 16)


def enabled() -> bool:
    return os.getenv('IMAGE_LOGO_ENABLED', '0').strip() != '0'


def is_image_document(mime: str, filename: str = '') -> bool:
    mime = (mime or '').lower().split(';', 1)[0].strip()
    return mime in PHOTO_MIMES or (mime in ('', 'application/octet-stream') and
                                   Path(filename or '').suffix.lower() in PHOTO_SUFFIXES)


@lru_cache(maxsize=1)
def _logo() -> Image.Image:
    with Image.open(LOGO) as source:
        logo = source.convert('RGBA')
    # Ignore almost invisible specks when measuring the logo's visual bounds.
    alpha = logo.getchannel('A')
    bounds = alpha.point(lambda v: 255 if v > 24 else 0).getbbox()
    if not bounds:
        raise ValueError('Логотип пустой')
    return logo.crop(bounds)


def brand_image(source: Path, destination: Path) -> Path:
    """One deterministic JPEG, with EXIF orientation, no source mutation or stretching."""
    with _RENDER_LOCK:
        return _brand_image(Path(source), Path(destination))


def _brand_image(source: Path, destination: Path) -> Path:
    if source.resolve() == destination.resolve():
        raise ValueError('Нельзя перезаписывать оригинал')
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        with Image.open(source) as im:
            w, h = im.size
            limit = MAX_PIXELS if im.format == 'JPEG' else MAX_OTHER_PIXELS
            if w * h > limit:
                raise ValueError(f'Изображение превышает безопасный лимит {limit//1_000_000} Мп')
            if getattr(im, 'n_frames', 1) != 1:
                raise ValueError('Анимированные и многостраничные изображения не поддерживаются')
            if im.format == 'JPEG':
                scale = min(1, MAX_SIDE / max(w, h))
                im.draft('RGB', (max(1, round(w*scale)), max(1, round(h*scale))))
            im.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS, reducing_gap=2.0)
            ImageOps.exif_transpose(im, in_place=True)
            rgba = im.convert('RGBA' if 'A' in im.getbands() or 'transparency' in im.info else 'RGB')
    # JPEG and Telegram sendPhoto don't retain alpha; use a dark neutral matte.
    w, h = rgba.size
    # Telegram photos require an aspect ratio <= 20. Pad only extreme panoramas.
    cw, ch = max(w, (h + 19)//20), max(h, (w + 19)//20)
    canvas = Image.new('RGB', (cw, ch), BACKGROUND)
    canvas.paste(rgba, ((cw-w)//2, (ch-h)//2), rgba if rgba.mode == 'RGBA' else None)
    rgba.close()
    short = min(canvas.size)
    width = max(1, round(short * LOGO_RATIO))
    margin = round(short * MARGIN_RATIO)
    logo = _logo()
    height = max(1, round(width * logo.height / logo.width))
    stamp = logo.resize((width, height), Image.Resampling.LANCZOS)
    canvas.paste(stamp, (margin, margin), stamp)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp = destination.with_suffix('.tmp')
    try:
        canvas.save(temp, format='JPEG', quality=92, subsampling=0)
        if temp.stat().st_size > 9_500_000:
            canvas.save(temp, format='JPEG', quality=85, subsampling=2)
        if temp.stat().st_size > 9_500_000:
            raise ValueError('Обработанное фото превышает лимит загрузки')
        temp.replace(destination)
    finally:
        temp.unlink(missing_ok=True)
        canvas.close()
        stamp.close()
    return destination
