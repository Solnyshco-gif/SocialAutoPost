# -*- coding: utf-8 -*-
"""Подготовка VK_CURL_ZB64 для Kosmos Autopost из Copy as cURL (bash).

Запуск в PowerShell: py vk_curl_prepare.py vk_auth.curl
Все данные обрабатываются локально; токены не выводятся на экран.
"""
import base64
import hashlib
import re
import shlex
import subprocess
import sys
import zlib
from pathlib import Path
from urllib.parse import parse_qsl, parse_qs, urlsplit


def main():
    source = Path(sys.argv[1] if len(sys.argv) > 1 else 'vk_auth.curl')
    if not source.is_file():
        raise SystemExit(f'Не найден файл {source}. Поместите скрипт рядом с vk_auth.curl.')
    text = source.read_text(encoding='utf-8-sig').strip()
    # ANSI-C style quoting in Edge, e.g. -b $'cookie=...\\u0021'
    # Python shlex does not implement the $'...' shell convention.
    # The cookie header typically has no literal single quotes.
    pattern = re.compile(r"(?P<prefix>(?:^|\s)(?:-b|--cookie)\s+)\$'(?P<val>(?:\\.|[^'\\])*)'", re.S)
    matched = False

    def normalize_cookie(m):
        nonlocal matched
        matched = True
        value = m.group('val')
        value = re.sub(r'\\u([0-9a-fA-F]{4})', lambda x: chr(int(x.group(1), 16)), value)
        value = re.sub(r'\\x([0-9a-fA-F]{2})', lambda x: chr(int(x.group(1), 16)), value)
        value = value.replace(r"\'", "'").replace(r'\\', '\\')
        if "'" in value:
            raise ValueError('В cookies обнаружена одинарная кавычка — нужна ручная проверка формата.')
        return m.group('prefix') + "'" + value + "'"

    text = pattern.sub(normalize_cookie, text)
    text = text.replace('\\\r\n', ' ').replace('\\\n', ' ')
    try:
        args = shlex.split(text, posix=True)
    except ValueError as e:
        raise SystemExit('Ошибка формата cURL: ' + str(e))
    if not args or args[0].lower() not in ('curl', 'curl.exe'):
        raise SystemExit('Файл должен содержать cURL (bash), начинающийся с curl.')

    params = {}
    i = 1
    while i < len(args):
        if args[i] in ('--url', '-b', '--cookie', '--data-raw', '--data', '-d'):
            if i + 1 >= len(args):
                raise SystemExit('Неполный параметр ' + args[i])
            params[args[i]] = args[i+1]
            i += 1
        elif args[i].startswith('https://'):
            params.setdefault('--url', args[i])
        i += 1
    url = params.get('--url', '')
    parsed = urlsplit(url)
    if not (parsed.scheme == 'https' and parsed.hostname == 'login.vk.ru' and
            parsed.path in ('', '/') and parse_qs(parsed.query).get('act') == ['web_token']):
        raise SystemExit('Нужен запрос https://login.vk.ru/?act=web_token.')
    cookie = params.get('-b') or params.get('--cookie') or ''
    if not cookie or cookie.startswith('$'):
        raise SystemExit('Cookies не найдены или содержат неподдерживаемое quoting.')
    form = dict(parse_qsl(params.get('--data-raw') or params.get('--data') or params.get('-d') or ''))
    if not (form.get('version') and form.get('app_id')):
        raise SystemExit('В теле cURL не хватает version или app_id.')

    packed = base64.b64encode(zlib.compress(text.encode('utf-8'))).decode('ascii')
    try:
        subprocess.run(['clip.exe'], input=packed, text=True, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except (OSError, subprocess.CalledProcessError):
        raise SystemExit('Не удалось скопировать в буфер Windows через clip.exe.')
    print('Формат cURL проверен. VK_CURL_ZB64 скопирован в буфер обмена.')
    print('Контрольный код сессии для Deplexo:', hashlib.sha256(packed.encode('ascii')).hexdigest()[:16])
    print('Авторизация ВК здесь не проверяется: окончательная проверка будет после Redeploy.')
    print('Вставьте значение в Environment Variables Deplexo и выполните Redeploy.')
    if matched:
        print('Формат cookies Edge ($\'...\') исправлен.')


if __name__ == '__main__':
    main()
