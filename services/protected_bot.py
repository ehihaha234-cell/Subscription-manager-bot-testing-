from typing import Any, Optional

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
        if not owner_id or chat_id is None or chat_id <= 0 or chat_id == self._seller_owner_id:
            return result
        try:
            from database.banned_message_tracking import record_message
            messages = result if isinstance(result, (list, tuple)) else [result]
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

