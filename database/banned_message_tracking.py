"""Track private messages sent by clone bots for optional ban cleanup."""
from datetime import datetime, timezone
from database.mongo import get_database

COLLECTION = "seller_ban_message_tracking"
MAX_TRACKED_PER_USER = 10000

def _c():
    return get_database()[COLLECTION]

async def record_message(owner_id: int, user_id: int, message_id: int):
    try:
        now = datetime.now(timezone.utc)
        cutoff = now.timestamp() - (48 * 60 * 60)
        key = {"owner_id": int(owner_id), "user_id": int(user_id)}
        # Only retain recent message IDs: Telegram cannot delete messages older
        # than 48 hours, and keeping an unlimited history would waste MongoDB space.
        await _c().update_one(
            key,
            {"$pull": {"message_ids": {"sent_at": {"$lt": cutoff}}}},
            upsert=True,
        )
        await _c().update_one(
            key,
            {"$push": {"message_ids": {"$each": [{"id": int(message_id), "sent_at": now.timestamp()}], "$slice": -MAX_TRACKED_PER_USER}},
             "$set": {"updated_at": now}},
            upsert=True,
        )
    except Exception:
        # Tracking must never interrupt normal message delivery.
        import logging
        logging.getLogger(__name__).exception("Could not track outgoing ban-cleanup message")

async def get_tracked_messages(owner_id: int, user_id: int):
    doc = await _c().find_one({"owner_id": int(owner_id), "user_id": int(user_id)}, {"message_ids": 1})
    result = []
    for item in (doc or {}).get("message_ids", []):
        # Accept legacy integer IDs created by the first tracking version.
        value = item.get("id") if isinstance(item, dict) else item
        try:
            value = int(value)
        except (TypeError, ValueError):
            continue
        if value > 0:
            result.append(value)
    return list(dict.fromkeys(result))

async def clear_tracked_messages(owner_id: int, user_id: int):
    await _c().delete_one({"owner_id": int(owner_id), "user_id": int(user_id)})
