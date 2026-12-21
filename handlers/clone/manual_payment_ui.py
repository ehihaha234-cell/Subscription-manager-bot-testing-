"""Clone-bot manual-payment editor: live preview and isolated media/settings."""
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

from database.seller_bots import get_bot_payment_media
from database.seller_data import get_seller_settings
from database.payment_gateways import get_gateway_config
from utils.manual_payment import compose_manual_payment_text

# Tracks the preview message separately from the editor message per clone/chat.
_PREVIEW_MESSAGE_IDS = {}


def manual_payment_keyboard(manual_enabled: bool, settings: dict, media: dict):
    has_media = bool((media or {}).get("file_id"))
    has_upi_id = bool(str(settings.get("upi_id") or "").strip())
    has_upi_name = bool(str(settings.get("upi_name") or "").strip())
    has_header = bool(str(settings.get("manual_payment_header") or "").strip())
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            f"{'✅' if manual_enabled else '❌'} {'Disable' if manual_enabled else 'Enable'} Manual Payment",
            callback_data="a_manual_toggle",
        )],
        [InlineKeyboardButton(f"🖼 Upload QR / Video{' ✅' if has_media else ''}", callback_data="a_set_qr"),
         InlineKeyboardButton("🗑️", callback_data="a_remove_qr")],
        [InlineKeyboardButton(f"🏦 Set UPI ID{' ✅' if has_upi_id else ''}", callback_data="a_set_upi_id"),
         InlineKeyboardButton("🗑️", callback_data="a_remove_upi_id")],
        [InlineKeyboardButton(f"👤 Set UPI Name{' ✅' if has_upi_name else ''}", callback_data="a_set_upi_name"),
         InlineKeyboardButton("🗑️", callback_data="a_remove_upi_name")],
        [InlineKeyboardButton(f"📝 Custom Header{' ✅' if has_header else ''}", callback_data="a_set_payment_header"),
         InlineKeyboardButton("🗑️", callback_data="a_remove_payment_header")],
        [InlineKeyboardButton("⬅ Back", callback_data="a_payment")],
    ])


async def render_clone_manual_payment_editor(bot, chat_id: int, owner_id: int, bot_id: int, *, delete_message_id=None):
    settings = await get_seller_settings(int(owner_id))
    media = await get_bot_payment_media(int(bot_id)) if bot_id else {"file_id": "", "media_type": "photo"}
    if not media.get("file_id"):
        media = {
            "file_id": str(settings.get("upi_qr_file_id") or ""),
            "media_type": str(settings.get("upi_qr_media_type") or "photo"),
        }
    if media.get("media_type") not in {"photo", "video", "image_document", "video_document"}:
        media["media_type"] = "photo"
    gateway_cfg = await get_gateway_config("seller", int(owner_id), decrypt=True)
    manual_enabled = bool(gateway_cfg.get("manual_enabled", True))
    preview_text = compose_manual_payment_text(
        header=settings.get("manual_payment_header") or "",
        title="💳 Manual Payment",
        plan="Selected Plan",
        amount="Plan Price",
        duration="Plan Duration",
        upi_id=settings.get("upi_id") or "",
        upi_name=settings.get("upi_name") or "",
        footer="Pay the amount and send your payment screenshot here.",
    )
    markup = manual_payment_keyboard(manual_enabled, settings, media)
    key = (int(bot_id or 0), int(chat_id))
    old_preview_id = _PREVIEW_MESSAGE_IDS.pop(key, None)
    if old_preview_id:
        try:
            await bot.delete_message(chat_id=int(chat_id), message_id=int(old_preview_id))
        except TelegramError:
            pass
    if delete_message_id:
        try:
            await bot.delete_message(chat_id=int(chat_id), message_id=int(delete_message_id))
        except TelegramError:
            pass

    file_id = str(media.get("file_id") or "")
    preview_message = None
    try:
        if file_id and media.get("media_type") == "video":
            preview_message = await bot.send_video(chat_id=int(chat_id), video=file_id, caption=preview_text)
        elif file_id and media.get("media_type") in {"image_document", "video_document"}:
            preview_message = await bot.send_document(chat_id=int(chat_id), document=file_id, caption=preview_text)
        elif file_id:
            preview_message = await bot.send_photo(chat_id=int(chat_id), photo=file_id, caption=preview_text)
    except TelegramError:
        # Keep editor accessible when an old Telegram file_id is no longer valid.
        preview_message = None
    if preview_message is None:
        preview_message = await bot.send_message(chat_id=int(chat_id), text=preview_text)
    _PREVIEW_MESSAGE_IDS[key] = int(preview_message.message_id)

    # Keep the original editor heading and controls in their own message below preview.
    return await bot.send_message(
        chat_id=int(chat_id),
        text="💵 Manual Payment",
        reply_markup=markup,
    )


async def send_clone_manual_payment_prompt(bot, q, context, state: str, prompt: str):
    chat_id = int(q.message.chat_id)
    try:
        await q.message.delete()
    except TelegramError:
        pass
    prompt_message = await bot.send_message(
        chat_id=chat_id,
        text=prompt,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Back", callback_data="a_manual_payment")]]),
    )
    context.user_data.clear()
    context.user_data[state] = True
    context.user_data["manual_editor_chat_id"] = chat_id
    context.user_data["manual_editor_prompt_id"] = int(prompt_message.message_id)
    return prompt_message
