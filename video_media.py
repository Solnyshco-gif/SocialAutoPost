"""Bounded local video validation and compatible MP4 preparation (no network)."""
from pathlib import Path
import json
import logging
import shutil
import subprocess
import math

LOG = logging.getLogger('tg_to_vk_max')

class VideoValidationError(RuntimeError):
    pass

def run(args, timeout=900):
    try:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=timeout, check=True)
    except (OSError, subprocess.SubprocessError):
        raise VideoValidationError('Видео: FFmpeg не смог проверить или обработать файл') from None
    return result.stdout

def probe(path):
    try:
        info = json.loads(run(['ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe', '-show_format', '-show_streams',
                               '-of', 'json', str(path)], timeout=60))
        streams = info['streams']
        video = next(s for s in streams if s['codec_type'] == 'video' and not s.get('disposition', {}).get('attached_pic'))
        audio = [s for s in streams if s['codec_type'] == 'audio']
        duration = float(info['format']['duration'])
        if not math.isfinite(duration) or duration <= 0 or int(video['width']) <= 0 or int(video['height']) <= 0:
            raise ValueError()
        return video, audio, duration
    except (KeyError, ValueError, TypeError, StopIteration):
        raise VideoValidationError('Видео: отсутствует корректная видеодорожка или длительность') from None

def sidecar(path):
    return Path(path).with_name(Path(path).name + '.v27.mp4')

def upload_path(path):
    """Reject an outdated or incomplete prepared video instead of uploading it."""
    original = Path(path)
    prepared = sidecar(original)
    if not prepared.is_file():
        return original
    source_stat = original.stat()
    prepared_stat = prepared.stat()
    if prepared_stat.st_size == 0 or prepared_stat.st_mtime_ns < source_stat.st_mtime_ns:
        raise VideoValidationError('Видео: подготовленный MP4 устарел или пуст; требуется повторная подготовка')
    return prepared

def prepare(path):
    path = Path(path)
    video, audio, duration = probe(path)
    target = sidecar(path)
    # Reserve room for remux/transcode; never modify the original downloaded file.
    if shutil.disk_usage(path.parent).free < path.stat().st_size + 32 * 1024 * 1024:
        raise VideoValidationError('Видео: недостаточно места для подготовки MP4')
    base = ['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-y', '-threads', '1',
            '-filter_threads', '1', '-protocol_whitelist', 'file,pipe', '-i', str(path), '-map', f"0:{video['index']}", '-map', '0:a:0?',
            '-map_metadata', '-1', '-map_chapters', '-1']
    compatible = (video.get('codec_name') == 'h264' and video.get('pix_fmt') == 'yuv420p'
                  and all(a.get('codec_name') == 'aac' for a in audio[:1]))
    try:
        # Transcoding decodes the source; remuxing is followed by a full decode check.
        if compatible:
            run(base + ['-c', 'copy', '-movflags', '+faststart', str(target)])
        else:
            run(base + ['-vf', 'scale=trunc(iw/2)*2:trunc(ih/2)*2', '-c:v', 'libx264',
                        '-threads', '1', '-preset', 'veryfast', '-crf', '22', '-pix_fmt', 'yuv420p',
                        '-c:a', 'aac', '-b:a', '128k', '-movflags', '+faststart', str(target)])
        out_video, out_audio, out_duration = probe(target)
        if out_video.get('codec_name') != 'h264' or out_video.get('pix_fmt') != 'yuv420p' or any(a.get('codec_name') != 'aac' for a in out_audio):
            raise VideoValidationError('Видео: подготовленный MP4 не прошёл проверку формата')
        if abs(out_duration - duration) > max(1.0, duration * .02):
            raise VideoValidationError('Видео: длительность после подготовки отличается от исходной')
        # Decode the entire prepared file, not just its metadata.
        run(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-threads', '1',
             '-filter_threads', '1', '-protocol_whitelist', 'file,pipe', '-i', str(target),
             '-map', '0:v:0', '-map', '0:a:0?', '-f', 'null', '-'])
        LOG.info('Видео: проверено и подготовлено MP4 H.264%s, %.1f с, %d байт (%s)',
                 '/AAC' if out_audio else '', out_duration, target.stat().st_size,
                 'без перекодирования' if compatible else 'перекодировано')
        return target
    except BaseException:
        target.unlink(missing_ok=True)
        raise
