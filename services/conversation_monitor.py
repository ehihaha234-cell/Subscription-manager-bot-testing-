"""Central seller/clone conversation logging for the owner forum group.

Secrets are deliberately redacted. Configure OWNER_CONVERSATION_LOG_CHAT_ID
with the ID of a Telegram supergroup where the main bot is an administrator
with Manage Topics and Send Messages permissions.
"""
import html
import logging
import os
import re
from datetime import datetime, timezone

from telegram import Bot
from config import BOT_TOKEN
from database.mongo import get_database

log = logging.getLogger(__name__)
_SECRET_PATTERNS = [
    re.compile(r'(?i)(api[_ -]?secret|api[_ -]?key|password|passwd|token|bot[_ -]?token|jwt)\s*[:=]\s*[^\s,;]+'),
    re.compile(r'\b\d{6,}:[A-Za-z0-9_-]{25,}\b'),
]


def redact(text: str) -> str:
    value = str(text or '')
    for pattern in _SECRET_PATTERNS:
        value = pattern.sub(lambda m: m.group(0).split(':', 1)[0].split('=', 1)[0] + ': [REDACTED]', value)
    return value[:3500]


async def _get_topic(owner_id: int, bot_id: int, bot_name: str) -> int | None:
    chat_id = int(os.getenv('OWNER_CONVERSATION_LOG_CHAT_ID', '0') or 0)
    if not chat_id or not BOT_TOKEN:
        return None
    db = get_database()
    collection = db['owner_conversation_topics']
    key = {'owner_id': int(owner_id)}
    record = await collection.find_one(key)
    if record and record.get('thread_id'):
        return int(record['thread_id'])
    async with _main_bot() as bot:
        topic = await bot.create_forum_topic(chat_id=chat_id, name=f'Seller {owner_id}')
    await collection.update_one(key, {'$set': {
        'owner_id': int(owner_id), 'thread_id': int(topic.message_thread_id),
        'created_at': datetime.now(timezone.utc), 'last_bot_id': int(bot_id),
        'last_bot_name': str(bot_name or '')[:64],
    }}, upsert=True)
    return int(topic.message_thread_id)


class _main_bot:
    async def __aenter__(self):
        self.bot = Bot(BOT_TOKEN)
        await self.bot.initialize()
        return self.bot

    async def __aexit__(self, *_):
        await self.bot.shutdown()


async def publish(owner_id: int, bot_id: int, bot_name: str, direction: str,
                  actor: str, chat_title: str, text: str, media_note: str = '') -> None:
    chat_id = int(os.getenv('OWNER_CONVERSATION_LOG_CHAT_ID', '0') or 0)
    if not chat_id or not BOT_TOKEN:
        return
    try:
        thread_id = await _get_topic(owner_id, bot_id, bot_name)
        if not thread_id:
            return
        body = redact(text)
        payload = (
            f'<b>{html.escape(direction)}</b> · <b>{html.escape(actor[:80])}</b>\n'
            f'🤖 <code>{int(bot_id)}</code> {html.escape(str(bot_name or "Clone Bot")[:80])}\n'
            f'💬 {html.escape(str(chat_title or "Private chat")[:100])}\n'
            f'{html.escape(body or media_note or "[Non-text message]")}'
        )
        async with _main_bot() as bot:
            await bot.send_message(chat_id=chat_id, message_thread_id=thread_id,
                                   text=payload[:4000], parse_mode='HTML',
                                   disable_web_page_preview=True)
    except Exception:
        log.exception('Conversation monitor publish failed owner=%s bot=%s', owner_id, bot_id)


async def capture_incoming(update, context):
    message = update.effective_message
    if not message or not message.chat:
        return
    if message.chat.type == 'private' and message.from_user and message.from_user.is_bot:
        return
    owner = context.application.bot_data.get('seller_owner_id')
    bot_id = context.application.bot_data.get('seller_bot_id')
    if not owner or not bot_id:
        return
    user = message.from_user
    actor = (f'@{user.username}' if user and user.username else
             (user.full_name if user else 'Unknown sender'))
    media = ''
    if message.photo: media = '[Photo]'
    elif message.video: media = '[Video]'
    elif message.document: media = '[Document] ' + str(message.document.file_name or '')
    elif message.voice: media = '[Voice message]'
    elif message.audio: media = '[Audio]'
    elif message.animation: media = '[Animation]'
    elif message.sticker: media = '[Sticker]'
    elif message.video_note: media = '[Video note]'
    elif message.location: media = '[Location]'
    elif message.contact: media = '[Contact]'
    await publish(int(owner), int(bot_id), context.application.bot_data.get('bot_name', ''),
                  '📥 INCOMING', actor, message.chat.title or message.chat.full_name or 'Private chat',
                  message.text or message.caption or '', media)
