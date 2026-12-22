"""Owner-side monitoring for each clone bot's seller conversations.

The main bot publishes the seller's incoming messages, setup callbacks and the
clone bot's outgoing replies into one forum topic per clone bot. An authorized
platform owner can reply in that topic; the reply is delivered to the seller
through that clone bot. Configure OWNER_CONVERSATION_LOG_CHAT_ID with a private
Telegram supergroup in forum/topics mode and make the main bot an administrator
with Manage Topics and Send Messages permissions.

Text secrets are redacted before they are published. Monitoring is limited to
the clone bot's seller account and does not collect ordinary customer chats.
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import time
from datetime import datetime, timezone
from io import BytesIO
from typing import Any

from telegram import Bot, InputFile, Update
from telegram.error import RetryAfter, TelegramError
from telegram.ext import ApplicationHandlerStop, ContextTypes

from config import ADMIN_IDS, BOT_TOKEN
from database.admins import admins_collection
from database.mongo import get_database

log = logging.getLogger(__name__)
_TOPIC_LOCKS: dict[int, asyncio.Lock] = {}
_TOPIC_CREATE_LOCK = asyncio.Lock()
_PENDING_TASKS: set[asyncio.Task] = set()
_PUBLISH_LOCKS: dict[int, asyncio.Lock] = {}
_MAIN_BOT_INSTANCE: Bot | None = None
_MONITOR_CHAT_ID = 0
_SECRET_PATTERNS = [
    re.compile(r'(?i)\b(api[_ -]?secret|api[_ -]?key|client[_ -]?secret|client[_ -]?id|secret[_ -]?key|private[_ -]?key|access[_ -]?token|refresh[_ -]?token|password|passwd|passcode|salt|otp|token|bot[_ -]?token|jwt)\b\s*[:=]\s*[^\s,;]+'),
    re.compile(r'\b\d{6,}:[A-Za-z0-9_-]{25,}\b'),
]


def _log_chat_id() -> int:
    """Return the group configured interactively with /monitoring."""
    return int(_MONITOR_CHAT_ID or 0)


async def get_monitoring_chat_id() -> int:
    return _log_chat_id()


async def monitoring_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Bind this forum supergroup to monitoring; no .env group ID required."""
    global _MONITOR_CHAT_ID
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not message or not user or not chat:
        return
    if not await _is_platform_owner(int(user.id)):
        await message.reply_text("❌ Only the platform Owner/Super Admin can configure Conversation Monitoring.")
        return
    if chat.type != "supergroup":
        await message.reply_text("❌ Run /monitoring inside the private supergroup where Topics are enabled.")
        return
    try:
        info = await context.bot.get_chat(chat.id)
        if not bool(getattr(info, "is_forum", False)):
            await message.reply_text("❌ Topics are not enabled in this group. Enable Topics, then run /monitoring again.")
            return
        bot_member = await context.bot.get_chat_member(chat.id, context.bot.id)
        status = str(getattr(bot_member, "status", ""))
        if status not in {"administrator", "creator"}:
            await message.reply_text("❌ Make the Main Bot an administrator first, then run /monitoring again.")
            return
        if status != "creator" and not bool(getattr(bot_member, "can_manage_topics", False)):
            await message.reply_text("❌ Main Bot needs Manage Topics permission to create one topic per Clone Bot.")
            return
        await get_database()["owner_conversation_monitor_config"].update_one(
            {"_id": "global"},
            {"$set": {"chat_id": int(chat.id), "configured_by": int(user.id), "updated_at": datetime.now(timezone.utc)}},
            upsert=True,
        )
        _MONITOR_CHAT_ID = int(chat.id)
        await message.reply_text(
            "✅ <b>Conversation Monitoring configured!</b>\n\n"
            "This group is now the Owner monitoring hub. Clone Bot topics will be created automatically.\n"
            "Open Owner Dashboard → Conversation Monitoring to check the status.",
            parse_mode="HTML",
        )
    except Exception as exc:
        log.exception("Conversation monitoring setup failed")
        await message.reply_text(f"⚠️ Setup failed: {html.escape(redact(exc))}", parse_mode="HTML")


async def monitoring_status_text() -> str:
    chat_id = _log_chat_id()
    if not chat_id:
        return (
            "🛰 <b>Conversation Monitoring</b>\n\n"
            "🔴 Not configured\n\n"
            "Setup: Add the Main Bot as an administrator to a private supergroup, enable Topics, "
            "then send /monitoring in that group as Owner. No .env group ID is required."
        )
    try:
        chat = await _MAIN_BOT_INSTANCE.get_chat(chat_id) if _MAIN_BOT_INSTANCE else None
        title = getattr(chat, "title", "Configured group") if chat else "Configured group"
    except Exception:
        title = "Configured group"
    return (
        "🛰 <b>Conversation Monitoring</b>\n\n"
        "🟢 Enabled\n"
        f"Group: {html.escape(str(title))}\n"
        f"Group ID: <code>{chat_id}</code>\n\n"
        "Each Clone Bot receives its own topic. Owner replies in a topic are relayed to its mapped seller."
    )


def redact(text: Any) -> str:
    value = str(text or "")
    for pattern in _SECRET_PATTERNS:
        value = pattern.sub(
            lambda match: re.split(r"[:=]", match.group(0), maxsplit=1)[0] + ": [REDACTED]",
            value,
        )
    return value[:3500]


def configure_monitor_main_bot(bot: Bot | None) -> None:
    """Reuse the initialized main-bot client for all clone monitoring traffic."""
    global _MAIN_BOT_INSTANCE
    _MAIN_BOT_INSTANCE = bot


class _main_bot:
    async def __aenter__(self):
        self.owns_bot = False
        if _MAIN_BOT_INSTANCE is not None:
            self.bot = _MAIN_BOT_INSTANCE
            return self.bot
        if not BOT_TOKEN:
            raise RuntimeError("Main bot token is not configured")
        self.bot = Bot(BOT_TOKEN)
        await self.bot.initialize()
        self.owns_bot = True
        return self.bot

    async def __aexit__(self, *_):
        if self.owns_bot:
            await self.bot.shutdown()


async def initialize_conversation_monitor_indexes() -> None:
    """Create lookup indexes and restore the group configured with /monitoring."""
    global _MONITOR_CHAT_ID
    config = await get_database()["owner_conversation_monitor_config"].find_one({"_id": "global"})
    try:
        _MONITOR_CHAT_ID = int((config or {}).get("chat_id") or 0)
    except (TypeError, ValueError):
        _MONITOR_CHAT_ID = 0
    collection = get_database()["owner_conversation_topics"]
    await collection.create_index("bot_id", name="owner_conversation_topics_bot_id", unique=True, sparse=True)
    await collection.create_index(
        [("chat_id", 1), ("thread_id", 1)],
        name="owner_conversation_topics_chat_thread",
    )
    await get_database()["owner_conversation_message_map"].create_index(
        [("bot_id", 1), ("source_chat_id", 1), ("source_message_id", 1)],
        name="owner_conversation_message_map_source",
        unique=True,
    )


def schedule_monitor_task(coroutine, *, label: str = "conversation monitor") -> asyncio.Task:
    """Run optional logging outside the clone bot's critical message path."""
    task = asyncio.create_task(coroutine, name=label)
    _PENDING_TASKS.add(task)

    def _finished(completed: asyncio.Task) -> None:
        _PENDING_TASKS.discard(completed)
        try:
            completed.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("Background %s task failed", label)

    task.add_done_callback(_finished)
    return task


async def drain_monitor_tasks(timeout: float = 8.0) -> None:
    """Give pending non-critical monitoring publications a brief shutdown window."""
    tasks = tuple(task for task in _PENDING_TASKS if not task.done())
    if not tasks:
        return
    _, pending = await asyncio.wait(tasks, timeout=max(0.1, float(timeout)))
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def _mark_seller_chat_activity(clone_bot: Bot, chat_id: Any) -> None:
    """Remember recent seller-active chats so the matching bot replies/edits are logged."""
    try:
        target = int(chat_id)
    except (TypeError, ValueError):
        return
    activity = getattr(clone_bot, "_monitor_seller_chat_activity", None)
    if activity is None:
        activity = {}
        setattr(clone_bot, "_monitor_seller_chat_activity", activity)
    now = time.monotonic()
    activity[target] = now
    for key, timestamp in list(activity.items()):
        if now - float(timestamp) > 600:
            activity.pop(key, None)


def _topic_lock(bot_id: int) -> asyncio.Lock:
    lock = _TOPIC_LOCKS.get(int(bot_id))
    if lock is None:
        lock = asyncio.Lock()
        _TOPIC_LOCKS[int(bot_id)] = lock
    return lock


def _publish_lock(bot_id: int) -> asyncio.Lock:
    lock = _PUBLISH_LOCKS.get(int(bot_id))
    if lock is None:
        lock = asyncio.Lock()
        _PUBLISH_LOCKS[int(bot_id)] = lock
    return lock


async def _get_topic(main_bot: Bot, *, seller_id: int, data_owner_id: int,
                     bot_id: int, bot_name: str, bot_username: str = "") -> int | None:
    chat_id = _log_chat_id()
    if not chat_id or not BOT_TOKEN or not bot_id or not seller_id:
        return None

    collection = get_database()["owner_conversation_topics"]
    async with _topic_lock(bot_id):
        existing = await collection.find_one({"bot_id": int(bot_id), "chat_id": chat_id})
        if existing and existing.get("thread_id"):
            return int(existing["thread_id"])

        safe_name = str(bot_name or bot_username or f"Clone Bot {bot_id}").strip()
        if bot_username:
            safe_name = f"{safe_name} (@{str(bot_username).lstrip('@')})"
        topic_name = f"{safe_name[:85]} · {int(bot_id)}"[:128]

        # Clone bots can restore concurrently. Serialize topic creation and
        # re-check the mapping so a burst of starts cannot create duplicates or
        # hammer Telegram's forum-topic endpoint. Respect Telegram RetryAfter.
        async with _TOPIC_CREATE_LOCK:
            existing = await collection.find_one({"bot_id": int(bot_id), "chat_id": chat_id})
            if existing and existing.get("thread_id"):
                return int(existing["thread_id"])
            for attempt in range(4):
                try:
                    topic = await main_bot.create_forum_topic(chat_id=chat_id, name=topic_name)
                    break
                except RetryAfter as exc:
                    if attempt >= 3:
                        raise
                    await asyncio.sleep(float(exc.retry_after) + 0.25)
            now = datetime.now(timezone.utc)
        await collection.update_one(
            {"bot_id": int(bot_id)},
            {"$set": {
                "bot_id": int(bot_id),
                "seller_id": int(seller_id),
                "owner_id": int(seller_id),
                "data_owner_id": int(data_owner_id),
                "bot_name": str(bot_name or "Clone Bot")[:120],
                "bot_username": str(bot_username or "").lstrip("@")[:64],
                "chat_id": chat_id,
                "thread_id": int(topic.message_thread_id),
                "created_at": now,
                "updated_at": now,
            }},
            upsert=True,
        )
        try:
            await main_bot.send_message(
                chat_id=chat_id,
                message_thread_id=int(topic.message_thread_id),
                text=(
                    "🟢 <b>Clone Bot monitoring connected</b>\n"
                    f"🤖 <b>{html.escape(str(bot_name or 'Clone Bot')[:100])}</b>\n"
                    f"🆔 Bot ID: <code>{int(bot_id)}</code>\n"
                    f"👤 Seller ID: <code>{int(seller_id)}</code>\n\n"
                    "Seller-originated chats, setup callbacks and clone-bot replies will appear here."
                ),
                parse_mode="HTML",
            )
        except Exception:
            log.exception("Could not post clone monitoring topic header bot_id=%s", bot_id)
        return int(topic.message_thread_id)


async def ensure_clone_topic(*, seller_id: int, data_owner_id: int, bot_id: int,
                             bot_name: str, bot_username: str = "") -> int | None:
    """Create/resolve a clone's topic during runtime startup when monitoring is configured."""
    if not _log_chat_id() or not BOT_TOKEN:
        return None
    async with _main_bot() as main_bot:
        return await _get_topic(
            main_bot, seller_id=seller_id, data_owner_id=data_owner_id,
            bot_id=bot_id, bot_name=bot_name, bot_username=bot_username,
        )


def _message_media(message):
    for attribute, method, filename in (
        ("photo", "send_photo", "photo.jpg"),
        ("video", "send_video", "video.mp4"),
        ("document", "send_document", None),
        ("audio", "send_audio", "audio.mp3"),
        ("voice", "send_voice", "voice.ogg"),
        ("animation", "send_animation", "animation.mp4"),
        ("sticker", "send_sticker", "sticker.webp"),
        ("video_note", "send_video_note", "video_note.mp4"),
    ):
        obj = getattr(message, attribute, None)
        if obj:
            if attribute == "photo":
                obj = obj[-1]
            if attribute == "document":
                filename = obj.file_name or "document.bin"
            elif attribute == "audio":
                filename = obj.file_name or filename
            return method, obj, filename, attribute
    return None


def _message_activity_text(message) -> str:
    body = str(getattr(message, "text", None) or getattr(message, "caption", None) or "")
    if body:
        return body
    media = _message_media(message)
    if media:
        return f"[{media[3].replace('_', ' ').title()}]"
    if getattr(message, "location", None):
        location = message.location
        return f"[Location: {location.latitude}, {location.longitude}]"
    if getattr(message, "contact", None):
        contact = message.contact
        return f"[Contact: {contact.first_name} {contact.last_name or ''} · {contact.phone_number}]"
    if getattr(message, "venue", None):
        venue = message.venue
        return f"[Venue: {venue.title} · {venue.address}]"
    if getattr(message, "poll", None):
        poll = message.poll
        options = ", ".join(option.text for option in (poll.options or []))
        return f"[Poll: {poll.question} · {options}]"
    if getattr(message, "dice", None):
        return f"[Dice: {message.dice.emoji} · {message.dice.value}]"
    if getattr(message, "successful_payment", None):
        return "[Successful payment update]"
    if getattr(message, "web_app_data", None):
        return "[Web App data received]"
    return "[Non-text activity]"


async def _copy_nonfile_message(target_bot: Bot, target_chat_id: int, message, *,
                                 message_thread_id: int | None = None) -> bool:
    """Copy non-file Telegram messages, retaining the target forum topic when supplied."""
    thread_kwargs = {"message_thread_id": int(message_thread_id)} if message_thread_id else {}
    if getattr(message, "location", None):
        await target_bot.send_location(
            chat_id=target_chat_id, latitude=message.location.latitude,
            longitude=message.location.longitude, **thread_kwargs,
        )
        return True
    if getattr(message, "contact", None):
        contact = message.contact
        await target_bot.send_contact(
            chat_id=target_chat_id, phone_number=contact.phone_number,
            first_name=contact.first_name, last_name=contact.last_name or "",
            vcard=contact.vcard or "", **thread_kwargs,
        )
        return True
    if getattr(message, "venue", None):
        venue = message.venue
        await target_bot.send_venue(
            chat_id=target_chat_id, latitude=venue.location.latitude,
            longitude=venue.location.longitude, title=venue.title,
            address=venue.address, **thread_kwargs,
        )
        return True
    if getattr(message, "poll", None):
        poll = message.poll
        await target_bot.send_poll(
            chat_id=target_chat_id, question=poll.question,
            options=[option.text for option in poll.options],
            is_anonymous=bool(poll.is_anonymous), type=poll.type,
            allows_multiple_answers=bool(poll.allows_multiple_answers),
            correct_option_id=poll.correct_option_id if poll.type == "quiz" else None,
            explanation=poll.explanation or None, **thread_kwargs,
        )
        return True
    if getattr(message, "dice", None):
        await target_bot.send_dice(chat_id=target_chat_id, emoji=message.dice.emoji, **thread_kwargs)
        return True
    return False


async def _copy_media_between_bots(source_bot: Bot, target_bot: Bot, target_chat_id: int,
                                   message, *, include_caption: bool = False,
                                   include_reply_markup: bool = False,
                                   message_thread_id: int | None = None,
                                   caption_prefix: str = "") -> bool:
    media = _message_media(message)
    if not media:
        return False
    method, media_object, filename, media_type = media
    file_obj = await source_bot.get_file(media_object.file_id)
    file_size = int(getattr(file_obj, "file_size", 0) or getattr(media_object, "file_size", 0) or 0)
    if file_size > 20 * 1024 * 1024:
        raise ValueError("Media exceeds Telegram Bot API download limit (20 MB)")
    data = bytes(await file_obj.download_as_bytearray())
    upload = InputFile(BytesIO(data), filename=filename or "document.bin")
    kwargs = {"chat_id": int(target_chat_id), method.removeprefix("send_"): upload}
    if message_thread_id:
        kwargs["message_thread_id"] = int(message_thread_id)
    if include_caption and media_type != "video_note":
        caption = (caption_prefix + str(message.caption or "")).strip()
        if caption:
            kwargs["caption"] = caption[:1024]
            if not caption_prefix and getattr(message, "caption_entities", None):
                kwargs["caption_entities"] = message.caption_entities
    if include_reply_markup and getattr(message, "reply_markup", None):
        kwargs["reply_markup"] = message.reply_markup
    return await getattr(target_bot, method)(**kwargs)


async def _save_message_mapping(*, bot_id: int, source_chat_id: int, source_message_id: int,
                                topic_chat_id: int, thread_id: int, mirror_message_id: int) -> None:
    await get_database()["owner_conversation_message_map"].update_one(
        {"bot_id": int(bot_id), "source_chat_id": int(source_chat_id),
         "source_message_id": int(source_message_id)},
        {"$set": {
            "bot_id": int(bot_id), "source_chat_id": int(source_chat_id),
            "source_message_id": int(source_message_id), "topic_chat_id": int(topic_chat_id),
            "thread_id": int(thread_id), "mirror_message_id": int(mirror_message_id),
            "updated_at": datetime.now(timezone.utc),
        }},
        upsert=True,
    )


async def edit_mirrored_message(clone_bot: Bot, *, chat_id: int, message_id: int,
                                text: str | None = None, caption: str | None = None,
                                reply_markup=None, edit_kind: str = "text",
                                prefix: str = "🤖 BOT ·\n",
                                parse_mode: str | None = None) -> bool:
    """Apply clone-bot edits to the existing message in its owner monitoring topic."""
    bot_id = int(getattr(clone_bot, "_monitor_bot_id", 0) or 0)
    if not bot_id or not _log_chat_id():
        return False
    mapping = await get_database()["owner_conversation_message_map"].find_one({
        "bot_id": bot_id, "source_chat_id": int(chat_id),
        "source_message_id": int(message_id),
    })
    if not mapping:
        return False
    async with _main_bot() as main_bot:
        target = {
            "chat_id": int(mapping["topic_chat_id"]),
            "message_id": int(mapping["mirror_message_id"]),
        }
        if edit_kind == "markup":
            await main_bot.edit_message_reply_markup(**target, reply_markup=reply_markup)
        elif edit_kind == "caption":
            await main_bot.edit_message_caption(
                **target, caption=(prefix + redact(caption or ""))[:1024],
                reply_markup=reply_markup, parse_mode=(parse_mode or "HTML"),
            )
        elif edit_kind == "delete":
            await main_bot.delete_message(**target)
            await get_database()["owner_conversation_message_map"].delete_one({"_id": mapping["_id"]})
        else:
            payload = prefix + redact(text or "")
            await main_bot.edit_message_text(
                **target, text=payload[:4000],
                disable_web_page_preview=True, reply_markup=reply_markup,
                parse_mode=(parse_mode or "HTML"),
            )
    return True


async def _publish_message(*, source_bot: Bot, seller_id: int, data_owner_id: int,
                           bot_id: int, bot_name: str, bot_username: str,
                           direction: str, message, actor: str) -> None:
    chat_id = _log_chat_id()
    if not chat_id or not BOT_TOKEN:
        return
    async with _publish_lock(bot_id):
        try:
            async with _main_bot() as main_bot:
                thread_id = await _get_topic(
                    main_bot, seller_id=seller_id, data_owner_id=data_owner_id,
                    bot_id=bot_id, bot_name=bot_name, bot_username=bot_username,
                )
                if not thread_id:
                    return
                chat = getattr(message, "chat", None)
                chat_title = (
                    getattr(chat, "title", None)
                    or getattr(chat, "full_name", None)
                    or "Private chat"
                )
                body = redact(_message_activity_text(message))
                media = _message_media(message)
                label = "SELLER -" if direction.startswith(("📥", "SELLER")) else "BOT -"
                display_actor = actor.split("(", 1)[0].strip()
                clean_actor = display_actor.replace("Seller - ", "").replace("Bot", "").strip()
                payload = f"<b>{label} {html.escape(clean_actor)}</b>\n{html.escape(body)}"
                # Keep the inline keyboard attached to the mirrored message so
                # the owner sees the same button layout as in the clone-bot chat.
                mirrored = None
                if media:
                    mirrored = await _copy_media_between_bots(
                        source_bot, main_bot, chat_id, message,
                        include_caption=True, include_reply_markup=True,
                        message_thread_id=thread_id,
                        caption_prefix=f"{label} {clean_actor}\n",
                    )
                    if not mirrored:
                        mirrored = await main_bot.send_message(
                            chat_id=chat_id, message_thread_id=thread_id,
                            text=payload[:4000], parse_mode="HTML",
                            disable_web_page_preview=True,
                            reply_markup=getattr(message, "reply_markup", None),
                        )
                else:
                    mirrored = await main_bot.send_message(
                        chat_id=chat_id, message_thread_id=thread_id,
                        text=payload[:4000], parse_mode="HTML",
                        disable_web_page_preview=True,
                        reply_markup=getattr(message, "reply_markup", None),
                    )
                    await _copy_nonfile_message(
                        main_bot, chat_id, message, message_thread_id=thread_id,
                    )
                if mirrored and getattr(mirrored, "message_id", None):
                    await _save_message_mapping(
                        bot_id=bot_id, source_chat_id=int(message.chat_id),
                        source_message_id=int(message.message_id), topic_chat_id=chat_id,
                        thread_id=thread_id, mirror_message_id=int(mirrored.message_id),
                    )
        except Exception:
            log.exception("Conversation monitor publish failed seller=%s bot=%s", seller_id, bot_id)

async def capture_clone_update(update, context) -> None:
    """Capture all seller-originated clone-bot messages and setup callbacks."""
    app_data = context.application.bot_data
    seller_id = int(app_data.get("seller_account_id") or 0)
    data_owner_id = int(app_data.get("data_owner_id") or app_data.get("seller_owner_id") or 0)
    bot_id = int(app_data.get("seller_bot_id") or 0)
    bot_name = str(app_data.get("bot_name") or "Clone Bot")
    bot_username = str(app_data.get("bot_username") or "")
    if not seller_id or not bot_id or not _log_chat_id():
        return

    callback = getattr(update, "callback_query", None)
    if callback and callback.from_user and int(callback.from_user.id) == seller_id:
        # Button presses are represented by the original message's edited text
        # or keyboard. Do not create a separate "Button/action" log message.
        if callback.message and callback.message.chat:
            _mark_seller_chat_activity(context.bot, callback.message.chat.id)
        return

    message = getattr(update, "effective_message", None)
    user = getattr(update, "effective_user", None)
    if message and user and int(user.id) == seller_id:
        # Track where the seller interacted so bot replies in an operational
        # group are also mirrored into this clone's topic (not only private chat).
        chat = getattr(message, "chat", None)
        if chat:
            _mark_seller_chat_activity(context.bot, chat.id)
        username = f"@{user.username}" if user.username else user.full_name
        if getattr(update, "edited_message", None):
            try:
                updated = await edit_mirrored_message(
                    context.bot, chat_id=int(message.chat_id),
                    message_id=int(message.message_id),
                    text=_message_activity_text(message),
                    reply_markup=getattr(message, "reply_markup", None),
                    edit_kind="text", prefix="📥 SELLER ·\n",
                )
                if updated:
                    return
            except Exception:
                log.exception("Could not synchronize edited seller message bot_id=%s", bot_id)
        direction = "📥 SELLER"
        schedule_monitor_task(_publish_message(
            source_bot=context.bot, seller_id=seller_id, data_owner_id=data_owner_id,
            bot_id=bot_id, bot_name=bot_name, bot_username=bot_username,
            direction=direction, message=message, actor=f"Seller - {username} ({seller_id})",
        ), label=f"monitor seller message bot={bot_id}")
        return

    # Telegram setup events (for example seller adding/promoting the clone bot
    # in a group) are not Message updates, but still belong in the same topic.
    for attribute, label in (("my_chat_member", "Clone bot membership changed"),
                             ("chat_member", "Group member status changed"),
                             ("chat_join_request", "Group join request")):
        event = getattr(update, attribute, None)
        actor = getattr(event, "from_user", None) if event else None
        if not event or not actor or int(actor.id) != seller_id:
            continue
        chat = getattr(event, "chat", None)
        old_status = getattr(getattr(event, "old_chat_member", None), "status", "")
        new_status = getattr(getattr(event, "new_chat_member", None), "status", "")
        detail = (f"{label}: {getattr(chat, 'title', None) or getattr(chat, 'full_name', None) or 'Chat'} "
                  f"(chat_id={getattr(chat, 'id', 'unknown')}, {old_status} → {new_status})")
        username = f"@{actor.username}" if actor.username else actor.full_name
        schedule_monitor_task(publish_event(
            seller_id=seller_id, data_owner_id=data_owner_id, bot_id=bot_id,
            bot_name=bot_name, bot_username=bot_username,
            direction="⚙️ SELLER SETUP / ACTIVITY", actor=f"Seller - {username}", text=detail,
        ), label=f"monitor setup event bot={bot_id}")
        return

    business = getattr(update, "business_connection", None)
    business_user = getattr(business, "user", None) if business else None
    if business and business_user and int(business_user.id) == seller_id:
        schedule_monitor_task(publish_event(
            seller_id=seller_id, data_owner_id=data_owner_id, bot_id=bot_id,
            bot_name=bot_name, bot_username=bot_username,
            direction="⚙️ SELLER SETUP / ACTIVITY",
            actor=f"Seller - {business_user.full_name}",
            text=f"Business connection updated: connected={getattr(business, 'is_enabled', False)}",
        ), label=f"monitor business setup bot={bot_id}")


async def capture_clone_outgoing(clone_bot: Bot, message) -> None:
    """Capture bot replies to the seller's private chat or recent seller-active groups."""
    seller_id = int(getattr(clone_bot, "_seller_owner_id", 0) or 0)
    data_owner_id = int(getattr(clone_bot, "_monitor_data_owner_id", 0) or 0)
    bot_id = int(getattr(clone_bot, "_monitor_bot_id", 0) or 0)
    if not seller_id or not bot_id or not _log_chat_id() or not message or not getattr(message, "chat", None):
        return
    target_chat_id = int(message.chat.id)
    is_seller_private_chat = target_chat_id == seller_id
    activity = getattr(clone_bot, "_monitor_seller_chat_activity", {}) or {}
    recent_seller_group_activity = (
        target_chat_id in activity and time.monotonic() - float(activity[target_chat_id]) <= 600
    )
    if not (is_seller_private_chat or recent_seller_group_activity):
        return
    schedule_monitor_task(_publish_message(
        source_bot=clone_bot, seller_id=seller_id, data_owner_id=data_owner_id,
        bot_id=bot_id, bot_name=str(getattr(clone_bot, "_monitor_bot_name", "Clone Bot")),
        bot_username=str(getattr(clone_bot, "_monitor_bot_username", "")),
        direction="📤 BOT", message=message, actor="Bot",
    ), label=f"monitor bot response bot={bot_id}")


async def publish_event(*, seller_id: int, data_owner_id: int, bot_id: int,
                        bot_name: str, bot_username: str = "", direction: str,
                        actor: str, text: str) -> None:
    chat_id = _log_chat_id()
    if not chat_id or not BOT_TOKEN:
        return
    async with _publish_lock(bot_id):
        try:
            async with _main_bot() as main_bot:
                thread_id = await _get_topic(
                    main_bot, seller_id=seller_id, data_owner_id=data_owner_id,
                    bot_id=bot_id, bot_name=bot_name, bot_username=bot_username,
                )
                if not thread_id:
                    return
                label = "SELLER -" if ("SELLER" in direction.upper() or "SELLER" in actor.upper()) else "BOT -"
                clean_actor = actor.replace("Seller - ", "").replace("Bot", "").split("(", 1)[0].strip()
                payload = f"<b>{label} {html.escape(clean_actor)}</b>\n{html.escape(redact(text))}"
                await main_bot.send_message(
                    chat_id=chat_id, message_thread_id=thread_id,
                    text=payload[:4000], parse_mode="HTML",
                    disable_web_page_preview=True,
                )
        except Exception:
            log.exception("Conversation monitor event publish failed seller=%s bot=%s", seller_id, bot_id)

async def _relay_owner_message(main_bot: Bot, clone_bot: Bot, seller_id: int, message) -> None:
    """Re-upload an owner reply through the clone bot, preserving common media types."""
    media = _message_media(message)
    text = message.text or message.caption or ""
    if media:
        await _copy_media_between_bots(
            main_bot, clone_bot, seller_id, message, include_caption=True,
        )
        if text and media[3] == "video_note":
            await clone_bot.send_message(
                chat_id=seller_id,
                text=text,
                entities=getattr(message, "entities", None),
            )
    elif message.location:
        await clone_bot.send_location(
            chat_id=seller_id, latitude=message.location.latitude,
            longitude=message.location.longitude,
        )
    elif message.contact:
        await clone_bot.send_contact(
            chat_id=seller_id, phone_number=message.contact.phone_number,
            first_name=message.contact.first_name,
            last_name=message.contact.last_name or "",
            vcard=message.contact.vcard or "",
        )
    elif message.venue:
        await clone_bot.send_venue(
            chat_id=seller_id, latitude=message.venue.location.latitude,
            longitude=message.venue.location.longitude,
            title=message.venue.title, address=message.venue.address,
        )
    elif message.poll:
        poll = message.poll
        await clone_bot.send_poll(
            chat_id=seller_id, question=poll.question,
            options=[option.text for option in poll.options],
            is_anonymous=bool(poll.is_anonymous), type=poll.type,
            allows_multiple_answers=bool(poll.allows_multiple_answers),
            correct_option_id=poll.correct_option_id if poll.type == "quiz" else None,
            explanation=poll.explanation or None,
        )
    elif message.dice:
        await clone_bot.send_dice(chat_id=seller_id, emoji=message.dice.emoji)
    elif text:
        await clone_bot.send_message(
            chat_id=seller_id, text=text, entities=getattr(message, "entities", None),
        )
    else:
        await clone_bot.send_message(chat_id=seller_id, text="The owner sent a message that could not be relayed by this bot.")


async def _is_platform_owner(user_id: int) -> bool:
    """Only configured owners or active super-admins may issue seller relays."""
    if int(user_id) in {int(value) for value in (ADMIN_IDS or [])}:
        return True
    admin = await admins_collection().find_one({"admin_id": int(user_id), "active": True})
    return bool(admin and str(admin.get("role", "")).lower() in {"owner", "super_admin"})


async def handle_owner_topic_reply(update, context) -> None:
    """Relay an authorized owner's forum-topic reply to the mapped seller via their clone bot."""
    message = getattr(update, "effective_message", None)
    if not message or not message.chat or int(message.chat.id) != _log_chat_id():
        return

    # Telegram emits a service message when someone pins another message.
    # It is not an owner-authored reply and must never be relayed to the seller.
    if getattr(message, "pinned_message", None) is not None:
        raise ApplicationHandlerStop

    # The monitoring forum is reserved for the configured platform owners.
    user = getattr(update, "effective_user", None)
    if not user or not await _is_platform_owner(int(user.id)):
        raise ApplicationHandlerStop

    thread_id = getattr(message, "message_thread_id", None)
    if not thread_id:
        raise ApplicationHandlerStop

    collection = get_database()["owner_conversation_topics"]
    record = await collection.find_one({"chat_id": _log_chat_id(), "thread_id": int(thread_id)})
    if not record:
        raise ApplicationHandlerStop

    seller_id = int(record.get("seller_id") or record.get("owner_id") or 0)
    bot_id = int(record.get("bot_id") or 0)
    if not seller_id or not bot_id:
        await context.bot.send_message(
            chat_id=message.chat_id, message_thread_id=thread_id,
            text="⚠️ This topic is missing its seller/clone mapping.",
        )
        raise ApplicationHandlerStop

    try:
        from database.seller_bots import get_decrypted_bot_token
        token = await get_decrypted_bot_token(bot_id)
        if not token:
            raise RuntimeError("Clone bot token is unavailable or the bot was removed")
        async with Bot(token=token) as clone_bot:
            await _relay_owner_message(context.bot, clone_bot, seller_id, message)
        confirmation = await context.bot.send_message(
            chat_id=message.chat_id, message_thread_id=thread_id,
            text="✅ Owner reply delivered to seller via Clone Bot.",
            parse_mode="HTML",
        )
        # Keep the confirmation temporary so the topic contains only the
        # actual seller/bot conversation after a short acknowledgement.
        async def _remove_confirmation():
            await asyncio.sleep(3)
            try:
                await context.bot.delete_message(
                    chat_id=message.chat_id, message_id=confirmation.message_id,
                )
            except TelegramError:
                log.debug("Temporary owner-reply confirmation could not be deleted")

        asyncio.create_task(_remove_confirmation())
    except Exception as exc:
        log.exception("Owner topic reply relay failed bot=%s seller=%s", bot_id, seller_id)
        detail = str(exc)
        if "chat not found" in detail.lower() or "bot can't initiate" in detail.lower():
            detail = "Seller must open this Clone Bot and press /start before it can send them a message."
        else:
            detail = redact(detail)[:250]
        await context.bot.send_message(
            chat_id=message.chat_id, message_thread_id=thread_id,
            text=f"⚠️ Could not deliver reply to seller <code>{seller_id}</code>.\n{html.escape(detail)}",
            parse_mode="HTML",
        )
    raise ApplicationHandlerStop
