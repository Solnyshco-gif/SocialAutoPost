"""Find your Telegram account ID from a /start message to your newly created bot.
Run this locally BEFORE deploying the bridge. Never paste your bot token into chat.
"""
import getpass
import requests

secret = getpass.getpass('Введите токен нового бота (ввод скрыт): ').strip()
if not secret or ':' not in secret:
    raise SystemExit('Неверный формат токена')
try:
    res = requests.post('https://api.telegram.org/bot' + secret + '/getUpdates',
                        json={'timeout': 2, 'allowed_updates': ['message']}, timeout=10)
    data = res.json()
except (requests.RequestException, ValueError):
    raise SystemExit('Не удалось получить ответ Telegram. Проверьте соединение и токен.') from None
if not data.get('ok'):
    raise SystemExit('Telegram не разрешил getUpdates. Возможно, уже настроен webhook или токен неверен.')
shown = False
for update in data.get('result', []):
    message = update.get('message') or {}
    sender = message.get('from') or {}
    chat = message.get('chat') or {}
    if chat.get('type') == 'private' and sender.get('id'):
        print('Telegram ID:', sender['id'])
        print('Имя пользователя:', '@' + sender['username'] if sender.get('username') else '(не указано)')
        shown = True
if not shown:
    print('Откройте чат с новым ботом, отправьте /start и запустите эту проверку ещё раз.')
