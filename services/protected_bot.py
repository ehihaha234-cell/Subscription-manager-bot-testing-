from typing import Any, Optional
import time

from telegram.ext import ExtBot


class ProtectedExtBot(ExtBot):
    """Clone bot that protects newly sent content in private user chats.

    Protection is deliberately not applied to:
    - the clone bot seller/owner
    - groups, supergroups, and channels (negative chat IDs)
    """

    def __init__(self, token: str, owner_id: int, **kwargs: Any):
        super().__init__(token=token, **kwargs)
        self._content_protection_enabled = False
        self._seller_owner_id = int(owner_id)

    @property
    def content_protection_enabled(self) -> bool:
        return bool(self._content_protection_enabled)

    def set_content_protection(self, enabled: bool) -> None:
        self._content_protection_enabled = bool(enabled)

    def _extract_chat_id(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Optional[int]:
        value = kwargs.get("chat_id")
        if value is None and args:
            value = args[0]
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _protected_kwargs(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        data = dict(kwargs)
        chat_id = self._extract_chat_id(args, data)
        if (
            self._content_protection_enabled
            and chat_id is not None
            and chat_id > 0
            and chat_id != self._seller_owner_id
        ):
            data["protect_content"] = True
        return data

    async def _track_private_result(self, args: tuple[Any, ...], kwargs: dict[str, Any], result: Any):
        owner_id = getattr(self, "_tracking_owner_id", None)
        chat_id = self._extract_chat_id(args, kwargs)
        if not owner_id or chat_id is None:
            return result
        messages = result if isinstance(result, (list, tuple)) else [result]

        # The seller's own private conversation with this clone bot is mirrored
        # to the owner's per-clone forum topic. Keep this separate from the
        # customer-message tracking collection below.
        activity = getattr(self, "_monitor_seller_chat_activity", {}) or {}
        is_seller_private_chat = chat_id == self._seller_owner_id
        recent_seller_activity = (
            chat_id in activity
            and time.monotonic() - float(activity[chat_id]) <= 600
        )
        if is_seller_private_chat or recent_seller_activity:
            try:
                from services.conversation_monitor import capture_clone_outgoing
                for message in messages:
                    if getattr(message, "message_id", None):
                        await capture_clone_outgoing(self, message)
            except Exception:
                import logging
                logging.getLogger(__name__).exception("Seller conversation monitor failed")
            if is_seller_private_chat or chat_id <= 0:
                # Group/channel events are monitored only for a recent seller
                # interaction and are never written into customer DM tracking.
                return result

        if chat_id <= 0:
            return result

        try:
            from database.banned_message_tracking import record_message
            for message in messages:
                message_id = getattr(message, "message_id", None)
                if message_id:
                    await record_message(owner_id, chat_id, message_id)
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Outgoing message tracking failed")
        return result

    async def send_message(self, *args: Any, **kwargs: Any):
        result = await super().send_message(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def send_photo(self, *args: Any, **kwargs: Any):
        result = await super().send_photo(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def send_video(self, *args: Any, **kwargs: Any):
        result = await super().send_video(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def send_animation(self, *args: Any, **kwargs: Any):
        result = await super().send_animation(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def send_audio(self, *args: Any, **kwargs: Any):
        result = await super().send_audio(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def send_document(self, *args: Any, **kwargs: Any):
        result = await super().send_document(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def send_voice(self, *args: Any, **kwargs: Any):
        result = await super().send_voice(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def send_video_note(self, *args: Any, **kwargs: Any):
        result = await super().send_video_note(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def send_sticker(self, *args: Any, **kwargs: Any):
        result = await super().send_sticker(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def send_media_group(self, *args: Any, **kwargs: Any):
        result = await super().send_media_group(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def copy_message(self, *args: Any, **kwargs: Any):
        result = await super().copy_message(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def copy_messages(self, *args: Any, **kwargs: Any):
        result = await super().copy_messages(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def send_contact(self, *args: Any, **kwargs: Any):
        result = await super().send_contact(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def send_location(self, *args: Any, **kwargs: Any):
        result = await super().send_location(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def send_venue(self, *args: Any, **kwargs: Any):
        result = await super().send_venue(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def send_poll(self, *args: Any, **kwargs: Any):
        result = await super().send_poll(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def send_dice(self, *args: Any, **kwargs: Any):
        result = await super().send_dice(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def send_invoice(self, *args: Any, **kwargs: Any):
        result = await super().send_invoice(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def send_game(self, *args: Any, **kwargs: Any):
        result = await super().send_game(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def send_paid_media(self, *args: Any, **kwargs: Any):
        result = await super().send_paid_media(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)

    async def forward_message(self, *args: Any, **kwargs: Any):
        result = await super().forward_message(*args, **self._protected_kwargs(args, kwargs))
        return await self._track_private_result(args, kwargs, result)



    async def _monitor_seller_edit(self, chat_id: Any, text: str, action: str) -> None:
        try:
            target = int(chat_id)
        except (TypeError, ValueError):
            return
        activity = getattr(self, "_monitor_seller_chat_activity", {}) or {}
        is_seller_private_chat = target == self._seller_owner_id
        recent_seller_activity = (
            target in activity and time.monotonic() - float(activity[target]) <= 600
        )
        if not (is_seller_private_chat or recent_seller_activity):
            return
        try:
            from services.conversation_monitor import publish_event, schedule_monitor_task
            schedule_monitor_task(publish_event(
                seller_id=self._seller_owner_id,
                data_owner_id=int(getattr(self, "_monitor_data_owner_id", 0) or 0),
                bot_id=int(getattr(self, "_monitor_bot_id", 0) or 0),
                bot_name=str(getattr(self, "_monitor_bot_name", "Clone Bot")),
                bot_username=str(getattr(self, "_monitor_bot_username", "")),
                direction="✏️ BOT ACTIVITY", actor="Bot",
                text=f"{action} in chat {target}: {text or '[No text]'}",
            ), label=f"monitor bot edit bot={getattr(self, '_monitor_bot_id', 0)}")
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Seller conversation edit monitor failed")

    async def _sync_monitor_edit(self, chat_id, message_id, *, text=None, caption=None,
                                 reply_markup=None, edit_kind="text", parse_mode=None):
        try:
            from services.conversation_monitor import edit_mirrored_message
            if chat_id is None or message_id is None:
                return
            await edit_mirrored_message(
                self, chat_id=int(chat_id), message_id=int(message_id),
                text=text, caption=caption, reply_markup=reply_markup,
                edit_kind=edit_kind, parse_mode=parse_mode,
            )
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Monitoring mirror edit failed")

    async def edit_message_text(self, *args: Any, **kwargs: Any):
        result = await super().edit_message_text(*args, **kwargs)
        chat_id = kwargs.get("chat_id", args[1] if len(args) > 1 else None)
        message_id = kwargs.get("message_id", args[2] if len(args) > 2 else None)
        text = kwargs.get("text", args[0] if args else "")
        await self._sync_monitor_edit(
            chat_id, message_id, text=str(text or ""),
            reply_markup=kwargs.get("reply_markup"), edit_kind="text",
            parse_mode=(
                kwargs.get("parse_mode")
                or getattr(getattr(self, "defaults", None), "parse_mode", None)
            ),
        )
        return result

    async def edit_message_caption(self, *args: Any, **kwargs: Any):
        result = await super().edit_message_caption(*args, **kwargs)
        chat_id = kwargs.get("chat_id", args[1] if len(args) > 1 else None)
        message_id = kwargs.get("message_id", args[2] if len(args) > 2 else None)
        caption = kwargs.get("caption", args[0] if args else "")
        await self._sync_monitor_edit(
            chat_id, message_id, caption=str(caption or ""),
            reply_markup=kwargs.get("reply_markup"), edit_kind="caption",
            parse_mode=(
                kwargs.get("parse_mode")
                or getattr(getattr(self, "defaults", None), "parse_mode", None)
            ),
        )
        return result

    async def delete_message(self, *args: Any, **kwargs: Any):
        result = await super().delete_message(*args, **kwargs)
        chat_id = kwargs.get("chat_id", args[0] if args else None)
        message_id = kwargs.get("message_id", args[1] if len(args) > 1 else None)
        await self._sync_monitor_edit(chat_id, message_id, edit_kind="delete")
        return result

    async def edit_message_reply_markup(self, *args: Any, **kwargs: Any):
        result = await super().edit_message_reply_markup(*args, **kwargs)
        chat_id = kwargs.get("chat_id", args[0] if args else None)
        message_id = kwargs.get("message_id", args[1] if len(args) > 1 else None)
        await self._sync_monitor_edit(
            chat_id, message_id, reply_markup=kwargs.get("reply_markup"),
            edit_kind="markup",
        )
        return result

    async def edit_message_media(self, *args: Any, **kwargs: Any):
        result = await super().edit_message_media(*args, **kwargs)
        # Media replacement needs a fresh cross-bot upload. Keep the existing
        # mirrored message stable; its text/keyboard edits are synchronized above.
        return result

    async def delete_messages(self, *args: Any, **kwargs: Any):
        result = await super().delete_messages(*args, **kwargs)
        chat_id = kwargs.get("chat_id", args[0] if args else None)
        message_ids = kwargs.get("message_ids", args[1] if len(args) > 1 else [])
        await self._monitor_seller_edit(chat_id, str(message_ids), "Deleted messages")
        return result
