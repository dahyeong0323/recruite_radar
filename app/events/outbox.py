from __future__ import annotations
import httpx
from app.events.health import read_json
from app.telegram.outbox import classify_delivery_error
from app.vault.frontmatter import atomic_write_text
import json


def load_outbox(path):
    return read_json(path, {'deliveries': {}})


def save_outbox(path, data):
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + '\n')


async def send_event(client, chat_id, text, markup):
    # Reuse TelegramClient's configured HTTP client. Keep exception type internally
    # to distinguish definite failures; never log the token-bearing request URL.
    response = await client.client.post(client.base_url + '/sendMessage', json={
        'chat_id': chat_id, 'text': text, 'reply_markup': markup, 'disable_web_page_preview': False})
    response.raise_for_status()
    data = response.json()
    if not data.get('ok'):
        code = data.get('error_code', 500)
        synthetic = httpx.Response(code, request=response.request, json=data)
        raise httpx.HTTPStatusError('Telegram rejected event message', request=response.request, response=synthetic)
    message_id = data.get('result', {}).get('message_id')
    if type(message_id) is not int or message_id <= 0: raise ValueError('Telegram receipt missing')
    return message_id
