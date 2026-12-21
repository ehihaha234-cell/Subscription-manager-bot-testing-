import asyncio
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from uuid import uuid4
from pymongo import ReturnDocument
from database.mongo import get_database

SETTINGS="seller_settings"; PLANS="seller_plans"; PLAN_GROUPS="seller_plan_groups"; PLAN_GROUP_SUBS="seller_plan_group_subscriptions"; CHANNELS="seller_channels"; USERS="seller_users"
PAYMENTS="seller_payments"; SUBS="seller_subscriptions"; REFERRALS="seller_referrals"
BUSINESS_ACCOUNTS="seller_business_accounts"; BUSINESS_CONTACTS="seller_business_contacts"
PLAN_GROUP_COUNTERS="seller_plan_group_counters"


logger = logging.getLogger(__name__)

def c(name): return get_database()[name]


async def initialize_seller_data_indexes():
    await c(SETTINGS).create_index("owner_id", unique=True)
    await c(PLANS).create_index([("owner_id",1),("plan_id",1)], unique=True)
    await c(PLAN_GROUPS).create_index([("owner_id",1),("group_id",1)], unique=True)
    # Compound sparse indexes still index documents where owner_id exists but
    # plan_list_id is null. Older records contain null plan_list_id, causing
    # DuplicateKeyError during startup. Replace the legacy index with a partial
    # unique index that only covers real plan_list_id values.
    try:
        await c(PLAN_GROUPS).drop_index("owner_id_plan_list_id_1")
    except Exception as exc:
        if "index not found" not in str(exc).lower() and "not found" not in str(exc).lower():
            logger.warning("Could not drop legacy seller_plan_groups index: %s", exc)
    await c(PLAN_GROUPS).create_index(
        [("owner_id", 1), ("plan_list_id", 1)],
        name="owner_id_plan_list_id_nonnull_unique",
        unique=True,
        partialFilterExpression={"plan_list_id": {"$type": ["int", "long", "string"]}},
    )
    await c(PLANS).create_index([("owner_id",1),("group_id",1),("active",1)])
    await c(PLAN_GROUP_SUBS).create_index([("owner_id",1),("user_id",1),("group_id",1)], unique=True)
    await c(PLAN_GROUP_SUBS).create_index([("owner_id",1),("expiry_date",1),("active",1)])
    await c(PLAN_GROUP_SUBS).create_index([("owner_id",1),("target_chat_ids",1),("active",1)])
    await c(CHANNELS).create_index([("owner_id",1),("chat_id",1)], unique=True)
    await c(USERS).create_index([("owner_id",1),("user_id",1)], unique=True)
    await c(PAYMENTS).create_index([("owner_id",1),("status",1),("created_at",-1)])
    await c(SUBS).create_index([("owner_id",1),("user_id",1)], unique=True)
    await c(SUBS).create_index([("owner_id",1),("active",1),("expiry_date",1)])
    await c(REFERRALS).create_index([("owner_id",1),("referred_user_id",1)], unique=True)
    await c(REFERRALS).create_index([("owner_id",1),("referrer_user_id",1),("rewarded",1)])
    await c(BUSINESS_ACCOUNTS).create_index([("owner_id",1),("account_user_id",1)], unique=True)
    await c(BUSINESS_ACCOUNTS).create_index([("owner_id",1),("active",1),("created_at",1)])
    await c(BUSINESS_CONTACTS).create_index([("owner_id",1),("account_user_id",1),("peer_user_id",1)], unique=True)


async def ensure_seller_defaults(owner_id:int, bot_name="Subscription Bot"):
    now=datetime.now(timezone.utc)
    defaults={
        "owner_id":owner_id,
        "bot_name":bot_name,
        "welcome_message":f"👋 Welcome to {bot_name}!",
        "support_username":"",
        "currency":"INR",
        "timezone":"Asia/Kolkata",
        "reminder_days":1,
        "upi_id":"",
        "upi_name":"",
        "upi_qr_file_id":"",
        "upi_qr_media_type":"",
        "manual_payment_header":"",
        "welcome_media_type":"",
        "welcome_media_file_id":"",
        "welcome_buttons":[],
        "referral_reward_days":7,
        "referral_unlock_enabled":False,
        "referral_unlock_required":3,
        "referral_unlock_duration_days":30,
        "referral_unlock_target_chat_id":None,
        "referral_unlock_target_title":"",
        "referral_unlock_count_mode":"subscription",
        "business_automation_enabled":False,
        "business_welcome_enabled":True,
        "business_welcome_once":True,
        "business_welcome_reset_seconds":0,
        "business_reply_delay_seconds":0,
        "business_welcome_message":f"👋 Welcome to {bot_name}!",
        "business_welcome_media_type":"",
        "business_welcome_media_file_id":"",
        "business_welcome_buttons":[],
        "business_auto_reply_enabled":True,
        "business_auto_reply_message":"",
        "business_auto_reply_media_type":"",
        "business_auto_reply_media_file_id":"",
        "business_auto_reply_buttons":[],
        "business_templates_enabled":True,
        "business_reply_templates":[],
        "created_at":now,
        "updated_at":now,
    }
    await c(SETTINGS).update_one(
        {"owner_id":owner_id},
        {"$setOnInsert":defaults},
        upsert=True,
    )
    for key,value in defaults.items():
        if key in {"owner_id","created_at"}:
            continue
        await c(SETTINGS).update_one(
            {"owner_id":owner_id,key:{"$exists":False}},
            {"$set":{key:value,"updated_at":now}},
        )
    return await get_seller_settings(owner_id)


async def get_seller_settings(owner_id:int): return await c(SETTINGS).find_one({"owner_id":owner_id}) or {}
async def set_seller_setting(owner_id:int,key:str,value):
    allowed={"bot_name","welcome_message","support_username","currency","timezone","reminder_days","upi_id","upi_name","upi_qr_file_id","upi_qr_media_type","manual_payment_header","welcome_media_type","welcome_media_file_id","welcome_buttons","referral_reward_days","referral_unlock_enabled","referral_unlock_required","referral_unlock_duration_days","referral_unlock_target_chat_id","referral_unlock_target_title","referral_unlock_count_mode","business_automation_enabled","business_welcome_enabled","business_welcome_once","business_welcome_reset_seconds","business_reply_delay_seconds","business_welcome_message","business_welcome_media_type","business_welcome_media_file_id","business_welcome_buttons","business_auto_reply_enabled","business_auto_reply_message","business_auto_reply_media_type","business_auto_reply_media_file_id","business_auto_reply_buttons","business_templates_enabled","business_reply_templates","business_ignore_outgoing","business_anti_loop","business_flood_protection","business_working_hours_enabled","business_working_hours_start","business_working_hours_end","business_working_hours_timezone","business_action_button_mode"}
    if key not in allowed: raise ValueError("Unsupported setting")
    now=datetime.now(timezone.utc)
    await c(SETTINGS).update_one({"owner_id":owner_id},{"$set":{key:value,"updated_at":now},"$setOnInsert":{"owner_id":owner_id,"created_at":now}},upsert=True)


async def save_business_pending_auth(
    owner_id:int,
    *,
    attempt_id:str,
    step:str,
    phone:str,
    encrypted_session:str,
    phone_code_hash:str="",
    expires_at=None,
):
    """Persist the current MTProto login attempt so OTP and 2FA use the same auth key."""
    now=datetime.now(timezone.utc)
    if expires_at is None:
        expires_at=now+timedelta(minutes=10)
    payload={
        "attempt_id":str(attempt_id),
        "step":str(step),
        "phone":str(phone),
        "encrypted_session":str(encrypted_session),
        "phone_code_hash":str(phone_code_hash or ""),
        "created_at":now,
        "updated_at":now,
        "expires_at":expires_at,
    }
    await c(SETTINGS).update_one(
        {"owner_id":int(owner_id)},
        {
            "$set":{"business_pending_auth":payload,"updated_at":now},
            "$setOnInsert":{"owner_id":int(owner_id),"created_at":now},
        },
        upsert=True,
    )
    return payload


async def get_business_pending_auth(owner_id:int):
    doc=await c(SETTINGS).find_one(
        {"owner_id":int(owner_id)},
        {"business_pending_auth":1},
    )
    auth=(doc or {}).get("business_pending_auth")
    if not isinstance(auth,dict):
        return None
    expires_at=auth.get("expires_at")
    now=datetime.now(timezone.utc)
    if expires_at is not None:
        if getattr(expires_at,"tzinfo",None) is None:
            expires_at=expires_at.replace(tzinfo=timezone.utc)
        if expires_at<=now:
            await clear_business_pending_auth(owner_id,attempt_id=auth.get("attempt_id"))
            return None
    return auth


async def clear_business_pending_auth(owner_id:int, attempt_id:str|None=None):
    query={"owner_id":int(owner_id)}
    if attempt_id:
        query["business_pending_auth.attempt_id"]=str(attempt_id)
    result=await c(SETTINGS).update_one(
        query,
        {
            "$unset":{"business_pending_auth":""},
            "$set":{"updated_at":datetime.now(timezone.utc)},
        },
    )
    return result.modified_count>0


async def get_business_accounts(owner_id:int, active_only:bool=True):
    query={"owner_id":int(owner_id)}
    if active_only:
        query["active"]=True
    return await c(BUSINESS_ACCOUNTS).find(query).sort("created_at",1).to_list(length=100)


async def count_business_accounts(owner_id:int, active_only:bool=True):
    query={"owner_id":int(owner_id)}
    if active_only:
        query["active"]=True
    return await c(BUSINESS_ACCOUNTS).count_documents(query)


async def save_business_account(owner_id:int, account_user_id:int, *, phone:str="", username:str="", first_name:str=""):
    now=datetime.now(timezone.utc)
    await c(BUSINESS_ACCOUNTS).update_one(
        {"owner_id":int(owner_id),"account_user_id":int(account_user_id)},
        {
            "$set":{
                "phone":str(phone or ""),
                "username":str(username or ""),
                "first_name":str(first_name or ""),
                "active":True,
                "connection_status":"connected",
                "updated_at":now,
            },
            "$setOnInsert":{
                "owner_id":int(owner_id),
                "account_user_id":int(account_user_id),
                "created_at":now,
                "welcome_sent":0,
                "auto_replies_sent":0,
                "templates_used":0,
            },
        },
        upsert=True,
    )
    return await c(BUSINESS_ACCOUNTS).find_one({"owner_id":int(owner_id),"account_user_id":int(account_user_id)})


async def save_business_account_session(
    owner_id:int,
    account_user_id:int,
    *,
    encrypted_session:str,
    phone:str="",
    username:str="",
    first_name:str="",
):
    """Persist one authorized MTProto session for a seller account."""
    now=datetime.now(timezone.utc)
    await c(BUSINESS_ACCOUNTS).update_one(
        {"owner_id":int(owner_id),"account_user_id":int(account_user_id)},
        {
            "$set":{
                "phone":str(phone or ""),
                "username":str(username or ""),
                "first_name":str(first_name or ""),
                "encrypted_session":str(encrypted_session),
                "active":True,
                "connection_status":"connected",
                "last_connected_at":now,
                "updated_at":now,
            },
            "$setOnInsert":{
                "owner_id":int(owner_id),
                "account_user_id":int(account_user_id),
                "created_at":now,
                "welcome_sent":0,
                "auto_replies_sent":0,
                "templates_used":0,
            },
        },
        upsert=True,
    )
    return await c(BUSINESS_ACCOUNTS).find_one(
        {"owner_id":int(owner_id),"account_user_id":int(account_user_id)}
    )


async def get_business_account(owner_id:int, account_user_id:int):
    return await c(BUSINESS_ACCOUNTS).find_one({
        "owner_id":int(owner_id),
        "account_user_id":int(account_user_id),
    })


async def disconnect_business_account(owner_id:int, account_user_id:int):
    now=datetime.now(timezone.utc)
    result=await c(BUSINESS_ACCOUNTS).update_one(
        {"owner_id":int(owner_id),"account_user_id":int(account_user_id),"active":True},
        {
            "$set":{
                "active":False,
                "connection_status":"disconnected",
                "updated_at":now,
            },
            "$unset":{"encrypted_session":""},
        },
    )
    return result.matched_count>0


async def get_all_active_business_accounts():
    return await c(BUSINESS_ACCOUNTS).find({
        "active":True,
        "encrypted_session":{"$exists":True,"$ne":""},
    }).to_list(length=None)


async def get_business_contact(owner_id:int, account_user_id:int, peer_user_id:int):
    return await c(BUSINESS_CONTACTS).find_one({
        "owner_id":int(owner_id),
        "account_user_id":int(account_user_id),
        "peer_user_id":int(peer_user_id),
    })


async def claim_business_welcome(
    owner_id:int,
    account_user_id:int,
    peer_user_id:int,
    *,
    welcome_once:bool=True,
    force_new_conversation:bool=False,
    current_message_id:int=0,
    reset_seconds:int=0,
):
    """Claim a welcome only when one has not been delivered, or its reset interval elapsed.

    Existing contact records without ``welcome_sent_at`` are treated as never
    welcomed. This repairs legacy records created before welcome delivery was
    tracked and allows retries after a failed send.
    """
    now=datetime.now(timezone.utc)
    query={
        "owner_id":int(owner_id),
        "account_user_id":int(account_user_id),
        "peer_user_id":int(peer_user_id),
    }

    if force_new_conversation:
        await c(BUSINESS_CONTACTS).delete_one(query)

    if not welcome_once:
        await c(BUSINESS_CONTACTS).update_one(
            query,
            {
                "$set":{"last_message_at":now,"last_message_id":int(current_message_id or 0)},
                "$setOnInsert":{"first_message_at":now,"message_count":0},
                "$inc":{"message_count":1},
            },
            upsert=True,
        )
        return True

    existing = await c(BUSINESS_CONTACTS).find_one(query, {"_id": 0, "welcome_sent_at": 1})
    if not existing:
        try:
            await c(BUSINESS_CONTACTS).insert_one({
                **query,
                "first_message_at":now,
                "last_message_at":now,
                "last_message_id":int(current_message_id or 0),
                "message_count":1,
            })
            await increment_business_account_stat(owner_id,account_user_id,"conversations")
            return True
        except Exception:
            # A simultaneous first message may have inserted the record.
            existing = await c(BUSINESS_CONTACTS).find_one(query, {"_id": 0, "welcome_sent_at": 1})

    last_sent = (existing or {}).get("welcome_sent_at")
    eligible = last_sent is None
    if last_sent is not None and int(reset_seconds or 0) > 0:
        try:
            eligible = last_sent <= now - timedelta(seconds=max(0, int(reset_seconds)))
        except Exception:
            eligible = False

    if eligible:
        claim_filter = {**query, "welcome_sent_at": last_sent} if last_sent is not None else {
            **query, "$or": [{"welcome_sent_at": {"$exists": False}}, {"welcome_sent_at": None}]
        }
        result = await c(BUSINESS_CONTACTS).update_one(
            claim_filter,
            {"$set":{"welcome_claimed_at":now,"last_message_at":now,"last_message_id":int(current_message_id or 0)}, "$inc":{"message_count":1}},
        )
        if result.modified_count:
            return True

    await c(BUSINESS_CONTACTS).update_one(
        query,
        {"$set":{"last_message_at":now,"last_message_id":int(current_message_id or 0)}, "$inc":{"message_count":1}},
    )
    return False


async def set_business_welcome_message_ids(
    owner_id:int, account_user_id:int, peer_user_id:int, message_ids:list[int]
):
    """Store sent welcome message ids so chat clearing can be detected reliably."""
    ids=[int(x) for x in (message_ids or []) if int(x or 0)>0]
    result=await c(BUSINESS_CONTACTS).update_one(
        {
            "owner_id":int(owner_id),
            "account_user_id":int(account_user_id),
            "peer_user_id":int(peer_user_id),
        },
        {"$set":{
            "welcome_message_ids":ids[-20:],
            "welcome_tracking_version":2,
            "welcome_sent_at":datetime.now(timezone.utc),
        }},
    )
    return result.matched_count>0


async def business_automation_stats(owner_id:int):
    """Return Official Telegram Business Automation statistics only.

    Normal MTProto account data is intentionally excluded from this page.
    Customer totals are calculated from the official Business recipient
    collection, while automation actions are read from official connection
    counters and cumulative broadcast totals.
    """
    owner_id = int(owner_id)
    official_connections = "seller_official_business_connections"
    official_recipients = "business_automation_business_recipients"
    broadcast_collection = "business_automation_broadcast"

    active_accounts = await c(official_connections).count_documents(
        {"owner_id": owner_id, "enabled": True}
    )
    total_accounts = await c(official_connections).count_documents(
        {"owner_id": owner_id}
    )
    total_customers = await c(official_recipients).count_documents(
        {"owner_id": owner_id}
    )
    active_customers = await c(official_recipients).count_documents(
        {"owner_id": owner_id, "active": True}
    )

    ist = timezone(timedelta(hours=5, minutes=30))
    now_ist = datetime.now(ist)
    today_start_utc = now_ist.replace(
        hour=0, minute=0, second=0, microsecond=0
    ).astimezone(timezone.utc)
    active_today = await c(official_recipients).count_documents({
        "owner_id": owner_id,
        "active": True,
        "last_seen_at": {"$gte": today_start_utc},
    })

    fields = [
        "conversations", "welcome_sent", "auto_replies_sent", "templates_used",
        "plans_opened", "renew_opened", "profile_opened", "referral_opened",
    ]
    group = {"_id": None}
    for field in fields:
        group[field] = {"$sum": {"$ifNull": [f"${field}", 0]}}
    rows = await c(official_connections).aggregate([
        {"$match": {"owner_id": owner_id}},
        {"$group": group},
    ]).to_list(length=1)
    activity = rows[0] if rows else {}

    broadcast = await c(broadcast_collection).find_one(
        {"owner_id": owner_id},
        {
            "_id": 0,
            "broadcasts_sent": 1,
            "broadcast_recipients": 1,
            "broadcast_fully_delivered": 1,
            "broadcast_partially_delivered": 1,
            "broadcast_failed": 1,
            "last_report": 1,
            "last_sent_at": 1,
        },
    ) or {}
    last_report = broadcast.get("last_report") or {}

    return {
        "accounts": active_accounts,
        "accounts_total": total_accounts,
        "connected_users": active_customers,
        "customers_total": total_customers,
        "active_today": active_today,
        "conversations": max(
            total_customers,
            int(activity.get("conversations", 0) or 0),
        ),
        "welcome_sent": int(activity.get("welcome_sent", 0) or 0),
        "auto_replies_sent": int(activity.get("auto_replies_sent", 0) or 0),
        "templates_used": int(activity.get("templates_used", 0) or 0),
        "plans_opened": int(activity.get("plans_opened", 0) or 0),
        "renew_opened": int(activity.get("renew_opened", 0) or 0),
        "profile_opened": int(activity.get("profile_opened", 0) or 0),
        "referral_opened": int(activity.get("referral_opened", 0) or 0),
        "broadcasts_sent": int(broadcast.get("broadcasts_sent", 0) or 0),
        "broadcast_recipients": int(broadcast.get("broadcast_recipients", 0) or 0),
        "broadcast_fully_delivered": int(
            broadcast.get("broadcast_fully_delivered", 0) or 0
        ),
        "broadcast_partially_delivered": int(
            broadcast.get("broadcast_partially_delivered", 0) or 0
        ),
        "broadcast_failed": int(broadcast.get("broadcast_failed", 0) or 0),
        "last_broadcast_full": int(
            last_report.get("full", last_report.get("fully_delivered", last_report.get("sent", 0))) or 0
        ),
        "last_broadcast_partial": int(
            last_report.get("partial", last_report.get("partially_delivered", 0)) or 0
        ),
        "last_broadcast_failed": int(last_report.get("failed", 0) or 0),
        "last_broadcast_at": broadcast.get("last_sent_at"),
    }


async def increment_business_account_stat(owner_id:int, account_user_id:int, field:str, amount:int=1):
    allowed={
        "conversations","welcome_sent","auto_replies_sent","templates_used",
        "plans_opened","renew_opened","profile_opened","referral_opened",
    }
    if field not in allowed:
        raise ValueError("Unsupported business statistic")
    result=await c(BUSINESS_ACCOUNTS).update_one(
        {"owner_id":int(owner_id),"account_user_id":int(account_user_id),"active":True},
        {"$inc":{field:int(amount)},"$set":{"updated_at":datetime.now(timezone.utc)}},
    )
    return result.matched_count>0


async def _next_plan_list_id(owner_id):
    """Return the next four-digit plan-list ID for this bot only.

    The counter is scoped by owner_id, so IDs are never universal across
    clone bots.  Keep this allocation defensive because older installations
    may not have the counter document yet.
    """
    owner_id = int(owner_id)
    try:
        # Use an update pipeline here. A classic MongoDB update cannot safely
        # combine $setOnInsert and $inc on the same field (last_id), which was
        # causing ConflictingUpdateOperators on first Plan ID allocation.
        doc = await c(PLAN_GROUP_COUNTERS).find_one_and_update(
            {"_id": owner_id},
            [
                {
                    "$set": {
                        "owner_id": owner_id,
                        "last_id": {
                            "$add": [
                                {"$ifNull": ["$last_id", 1000]},
                                1,
                            ]
                        },
                    }
                }
            ],
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        if doc and doc.get("last_id") is not None:
            value = int(doc.get("last_id") or 0)
            if 1001 <= value <= 9999:
                return value
    except Exception:
        logger.exception("Plan ID counter allocation failed owner=%s", owner_id)

    # Fallback for old/misconfigured counter collections: derive the next
    # unused four-digit ID from this bot's active plan groups only.
    groups = await c(PLAN_GROUPS).find(
        {"owner_id": owner_id, "active": True},
        {"plan_list_id": 1},
    ).to_list(length=10000)
    used = set()
    for group in groups:
        try:
            value = int(group.get("plan_list_id"))
            if 1001 <= value <= 9999:
                used.add(value)
        except (TypeError, ValueError):
            continue
    for value in range(1001, 10000):
        if value not in used:
            # Best-effort repair of the counter so the next allocation remains
            # monotonic when the counter collection becomes available again.
            try:
                await c(PLAN_GROUP_COUNTERS).update_one(
                    {"_id": owner_id},
                    {"$max": {"last_id": value}, "$setOnInsert": {"owner_id": owner_id}},
                    upsert=True,
                )
            except Exception:
                pass
            return value
    raise ValueError("Plan ID limit reached. Only four-digit Plan IDs (1001-9999) are supported for this bot.")

async def _ensure_plan_group_ids(owner_id, groups=None):
    """Backfill four-digit plan-list IDs for old bundles without changing their group IDs."""
    owner_id = int(owner_id)
    if groups is None:
        groups = await c(PLAN_GROUPS).find({"owner_id": owner_id, "active": True}).sort("created_at", 1).to_list(length=100)
    missing = [g for g in groups if not str(g.get("plan_list_id") or "").isdigit()]
    if not missing:
        return groups

    # Bring the counter forward to the highest already-assigned ID, if any.
    assigned = [int(g["plan_list_id"]) for g in groups if str(g.get("plan_list_id") or "").isdigit() and 1001 <= int(g["plan_list_id"]) <= 9999]
    if assigned:
        counter = await c(PLAN_GROUP_COUNTERS).find_one({"_id": owner_id})
        if counter is None:
            await c(PLAN_GROUP_COUNTERS).update_one(
                {"_id": owner_id},
                {"$setOnInsert": {"owner_id": owner_id, "last_id": max(assigned)}},
                upsert=True,
            )
        else:
            await c(PLAN_GROUP_COUNTERS).update_one(
                {"_id": owner_id},
                {"$max": {"last_id": max(assigned)}},
            )

    for group in missing:
        plan_list_id = await _next_plan_list_id(owner_id)
        result = await c(PLAN_GROUPS).update_one(
            {"owner_id": owner_id, "group_id": str(group["group_id"]), "active": True, "plan_list_id": {"$exists": False}},
            {"$set": {"plan_list_id": plan_list_id, "updated_at": datetime.now(timezone.utc)}},
        )
        if result.modified_count:
            group["plan_list_id"] = plan_list_id
    return groups


async def create_plan_group(owner_id, chat_ids):
    """Create one plan-target bundle containing one or more connected chats."""
    owner_id = int(owner_id)
    clean_ids = []
    for value in (chat_ids or []):
        try:
            cid = int(value)
        except (TypeError, ValueError):
            continue
        if cid not in clean_ids:
            clean_ids.append(cid)
    if not clean_ids:
        raise ValueError("Select at least one connected group/channel")

    channels = await c(CHANNELS).find({
        "owner_id": owner_id,
        "chat_id": {"$in": clean_ids},
        "active": True,
    }).to_list(length=100)
    by_id = {int(x["chat_id"]): x for x in channels}
    missing = [cid for cid in clean_ids if cid not in by_id]
    if missing:
        raise ValueError("One or more selected chats are no longer connected")

    now = datetime.now(timezone.utc)
    group_id = uuid4().hex[:12]
    plan_list_id = await _next_plan_list_id(owner_id)
    targets = [
        {
            "chat_id": int(cid),
            "title": str(by_id[cid].get("title") or cid),
            "chat_type": str(by_id[cid].get("chat_type") or "group"),
        }
        for cid in clean_ids
    ]
    doc = {
        "owner_id": owner_id,
        "group_id": group_id,
        "plan_list_id": plan_list_id,
        "chat_ids": clean_ids,
        "targets": targets,
        "active": True,
        "created_at": now,
        "updated_at": now,
    }
    await c(PLAN_GROUPS).insert_one(doc)
    return doc

async def get_plan_group(owner_id, group_id):
    return await c(PLAN_GROUPS).find_one({"owner_id": int(owner_id), "group_id": str(group_id), "active": True})


async def update_plan_group(owner_id, group_id, chat_ids):
    """Update an existing plan-target bundle while preserving its group_id and plans."""
    owner_id = int(owner_id)
    group_id = str(group_id)
    clean_ids = []
    for value in (chat_ids or []):
        try:
            cid = int(value)
        except (TypeError, ValueError):
            continue
        if cid not in clean_ids:
            clean_ids.append(cid)
    if not clean_ids:
        raise ValueError("Select at least one connected group/channel")

    channels = await c(CHANNELS).find({
        "owner_id": owner_id,
        "chat_id": {"$in": clean_ids},
        "active": True,
    }).to_list(length=100)
    by_id = {int(x["chat_id"]): x for x in channels}
    missing = [cid for cid in clean_ids if cid not in by_id]
    if missing:
        raise ValueError("One or more selected chats are no longer connected")

    targets = [
        {
            "chat_id": int(cid),
            "title": str(by_id[cid].get("title") or cid),
            "chat_type": str(by_id[cid].get("chat_type") or "group"),
        }
        for cid in clean_ids
    ]
    now = datetime.now(timezone.utc)
    result = await c(PLAN_GROUPS).update_one(
        {"owner_id": owner_id, "group_id": group_id, "active": True},
        {"$set": {
            "chat_ids": clean_ids,
            "targets": targets,
            "updated_at": now,
        }}
    )
    if not result.matched_count:
        raise ValueError("Plan target group not found")

    # Keep every plan in this bundle synchronized with the edited target set.
    await c(PLANS).update_many(
        {"owner_id": owner_id, "group_id": group_id},
        {"$set": {"target_chat_ids": clean_ids, "updated_at": now}},
    )
    return await get_plan_group(owner_id, group_id)


async def get_plan_groups(owner_id):
    groups = await c(PLAN_GROUPS).find({"owner_id": int(owner_id), "active": True}).sort("created_at", 1).to_list(length=100)
    return await _ensure_plan_group_ids(owner_id, groups)

async def delete_plan_group(owner_id, group_id):
    owner_id = int(owner_id)
    group_id = str(group_id)
    result = await c(PLAN_GROUPS).update_one(
        {"owner_id": owner_id, "group_id": group_id, "active": True},
        {"$set": {"active": False, "updated_at": datetime.now(timezone.utc)}}
    )
    # Plans belong to this target bundle. Hide them atomically from future plan selection.
    if result.modified_count:
        await c(PLANS).update_many(
            {"owner_id": owner_id, "group_id": group_id},
            {"$set": {"active": False, "updated_at": datetime.now(timezone.utc)}}
        )
    return result.modified_count > 0

async def create_plan(owner_id, name, duration_text, duration_minutes, price, stars_price=0, group_id=None):
    """Create a subscription plan, optionally scoped to a plan-target bundle."""
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("Plan name is required")
    minutes = int(duration_minutes)
    if minutes <= 0:
        raise ValueError("Plan duration must be greater than 0")
    fiat_price = float(price)
    if fiat_price < 0:
        raise ValueError("Plan price cannot be negative")
    stars = int(stars_price or 0)
    if stars < 0:
        raise ValueError("Stars price cannot be negative")

    owner_id = int(owner_id)
    group_id = str(group_id or "").strip() or None
    target_chat_ids = []
    if group_id:
        group = await get_plan_group(owner_id, group_id)
        if not group:
            raise ValueError("Plan target group not found")
        target_chat_ids = [int(x) for x in group.get("chat_ids") or []]
        if not target_chat_ids:
            raise ValueError("Plan target group has no connected chats")

    now = datetime.now(timezone.utc)
    doc = {
        "owner_id": owner_id,
        "plan_id": uuid4().hex[:12],
        "group_id": group_id,
        "target_chat_ids": target_chat_ids,
        "name": clean_name,
        "duration_text": str(duration_text),
        "duration_minutes": minutes,
        "price": fiat_price,
        "stars_price": stars,
        "active": True,
        "created_at": now,
        "updated_at": now,
    }
    await c(PLANS).insert_one(doc)
    return doc

async def get_plan(owner_id, plan_id):
    return await c(PLANS).find_one({"owner_id": int(owner_id), "plan_id": str(plan_id)})

async def get_plans(owner_id, active_only=False, group_id=None):
    q={"owner_id":int(owner_id)}
    if active_only:
        q["active"]=True
    if group_id is not None:
        q["group_id"]=str(group_id)
    return await c(PLANS).find(q).sort("price",1).to_list(length=100)

async def update_plan(owner_id, plan_id, **values):
    values["updated_at"]=datetime.now(timezone.utc)
    r=await c(PLANS).update_one({"owner_id":int(owner_id),"plan_id":str(plan_id)},{"$set":values})
    return r.matched_count>0

async def delete_plan(owner_id,plan_id):
    return (await c(PLANS).delete_one({"owner_id":int(owner_id),"plan_id":str(plan_id)})).deleted_count>0


async def add_channel(owner_id,chat_id,title,chat_type):
    """Connect a subscription chat without implicitly activating new features.

    Existing connected chats keep their current settings. A genuinely new chat:
    - gets Subscription Guard disabled by default (admin must enable it);
    - gets Auto Invite enabled only when it is the first connected chat;
    - gets Auto Invite disabled for every subsequent connected chat.
    """
    owner_id = int(owner_id)
    chat_id = int(chat_id)
    now=datetime.now(timezone.utc)

    # Count only currently active connections. This decides the default for a
    # genuinely new connection; existing documents are never reset.
    existing_active = await c(CHANNELS).count_documents({
        "owner_id": owner_id,
        "active": True,
    })

    result = await c(CHANNELS).update_one(
        {"owner_id":owner_id,"chat_id":chat_id},
        {
            "$set":{"title":title,"chat_type":chat_type,"active":True,"updated_at":now},
            "$setOnInsert":{
                "owner_id":owner_id,
                "chat_id":chat_id,
                # Only the first connected subscription destination receives
                # automatic invite delivery by default.
                "auto_invite_enabled": existing_active == 0,
                "created_at":now,
            },
        },
        upsert=True,
    )

    # New connections must not silently become Subscription Guard targets.
    # We create an explicit disabled state so the legacy/default behaviour for
    # older connections remains untouched.
    if result.upserted_id is not None:
        await c("subscription_guard_chats").update_one(
            {"owner_id": owner_id, "chat_id": chat_id},
            {
                "$setOnInsert": {
                    "owner_id": owner_id,
                    "chat_id": chat_id,
                    "enabled": False,
                    "created_at": now,
                }
            },
            upsert=True,
        )

    return await c(CHANNELS).find_one({"owner_id":owner_id,"chat_id":chat_id})


async def get_channels(owner_id):
    return await c(CHANNELS).find({"owner_id":owner_id,"active":True}).to_list(length=100)


async def set_channel_auto_invite(owner_id:int, chat_id:int, enabled:bool):
    """Enable or disable automatic post-verification invite delivery for one chat."""
    result=await c(CHANNELS).update_one(
        {"owner_id":int(owner_id),"chat_id":int(chat_id),"active":True},
        {"$set":{"auto_invite_enabled":bool(enabled),"updated_at":datetime.now(timezone.utc)}},
    )
    return result.matched_count>0


async def save_owner_access_invite_link(owner_id:int, chat_id:int, invite_link:str):
    """Store the reusable, no-expiry owner access link for one connected chat."""
    now=datetime.now(timezone.utc)
    result=await c(CHANNELS).update_one(
        {"owner_id":int(owner_id),"chat_id":int(chat_id),"active":True},
        {"$set":{
            "owner_access_invite_link":str(invite_link),
            "owner_access_link_updated_at":now,
            "updated_at":now,
        }},
    )
    return result.matched_count>0
async def remove_channel(owner_id,chat_id): return (await c(CHANNELS).update_one({"owner_id":owner_id,"chat_id":int(chat_id)},{"$set":{"active":False,"updated_at":datetime.now(timezone.utc)}})).matched_count>0


async def upsert_user(owner_id,user):
    """Create/update and return the user in one MongoDB round trip."""
    now=datetime.now(timezone.utc)
    username=user.username or ""
    return await c(USERS).find_one_and_update(
        {"owner_id":owner_id,"user_id":user.id},
        {
            "$set":{
                "first_name":user.first_name,
                "last_name":user.last_name,
                "username":username,
                "username_normalized":username.lower(),
                "language_code":user.language_code,
                "updated_at":now,
            },
            "$setOnInsert":{
                "owner_id":owner_id,
                "user_id":user.id,
                "joined_at":now,
                "banned":False,
                "ban_reason":"",
            },
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
async def get_user(owner_id,user_id): return await c(USERS).find_one({"owner_id":owner_id,"user_id":user_id})
async def count_users(owner_id): return await c(USERS).count_documents({"owner_id":owner_id})


async def get_user_by_username(owner_id:int, username:str):
    normalized=username.strip().lstrip("@").lower()
    if not normalized:
        return None
    return await c(USERS).find_one(
        {"owner_id":owner_id,"username_normalized":normalized}
    )


async def set_user_ban(owner_id:int, user_id:int, banned:bool, reason:str=""):
    now=datetime.now(timezone.utc)
    result=await c(USERS).update_one(
        {"owner_id":owner_id,"user_id":int(user_id)},
        {"$set":{
            "banned":bool(banned),
            "ban_reason":reason.strip() if banned else "",
            "updated_at":now,
        }},
    )
    return result.matched_count>0


async def remove_subscription(owner_id:int, user_id:int):
    now=datetime.now(timezone.utc)
    result=await c(SUBS).update_one(
        {"owner_id":owner_id,"user_id":int(user_id)},
        {"$set":{
            "active":False,
            "removed_by_admin":True,
            "updated_at":now,
        }},
    )
    return result.matched_count>0


async def remove_plan_group_subscriptions(owner_id:int, user_id:int):
    """Remove all Plan Group subscriptions for one user and return their targets.

    Plan Group access is stored separately from the clone-wide subscription.
    Manual removal must therefore deactivate these records separately and give
    the caller the exact target chats from which Telegram access must be removed.
    """
    owner_id = int(owner_id)
    user_id = int(user_id)
    now = datetime.now(timezone.utc)

    rows = await c(PLAN_GROUP_SUBS).find({
        "owner_id": owner_id,
        "user_id": user_id,
        "active": True,
    }, {
        "group_id": 1,
        "target_chat_ids": 1,
    }).to_list(length=5000)

    if not rows:
        return {"removed": False, "target_chat_ids": []}

    await c(PLAN_GROUP_SUBS).update_many(
        {"owner_id": owner_id, "user_id": user_id, "active": True},
        {"$set": {
            "active": False,
            "removed_by_admin": True,
            "removed_at": now,
            "updated_at": now,
        }},
    )

    target_ids = []
    for row in rows:
        for value in row.get("target_chat_ids") or []:
            try:
                target_ids.append(int(value))
            except (TypeError, ValueError):
                continue
    return {
        "removed": True,
        "target_chat_ids": list(dict.fromkeys(target_ids)),
    }


async def create_payment(owner_id,user_id,plan,screenshot_file_id):
    now=datetime.now(timezone.utc)
    doc={"owner_id":owner_id,"payment_id":uuid4().hex[:16],"user_id":user_id,"plan_id":plan["plan_id"],"plan":plan["name"],"amount":plan["price"],"duration_text":plan["duration_text"],"duration_minutes":plan["duration_minutes"],"group_id":str(plan.get("group_id") or ""),"target_chat_ids":[int(x) for x in (plan.get("target_chat_ids") or [])],"screenshot_file_id":screenshot_file_id,"status":"pending","created_at":now,"updated_at":now,"notification_messages":[]}
    await c(PAYMENTS).insert_one(doc); return doc


async def add_payment_notification_messages(owner_id, payment_id, messages):
    """Store the exact Telegram message locations used for the pending-payment fan-out.

    Each item is {chat_id, message_id}. These references let the first approving
    or rejecting staff member update the same pending message in every notified
    staff/seller chat.
    """
    clean=[]
    for item in messages or []:
        try:
            chat_id=int(item.get("chat_id"))
            message_id=int(item.get("message_id"))
        except (TypeError, ValueError, AttributeError):
            continue
        clean.append({"chat_id":chat_id,"message_id":message_id})
    if not clean:
        return False
    # Merge with previously stored references. Multiple staff members can receive
    # the same pending-payment notification, so replacing this list would make
    # only the last recipient's message updatable after approval/rejection.
    existing = await c(PAYMENTS).find_one(
        {"owner_id":int(owner_id),"payment_id":str(payment_id)},
        {"notification_messages":1},
    )
    merged = []
    seen = set()
    for item in ((existing or {}).get("notification_messages") or []) + clean:
        try:
            ref = {"chat_id": int(item.get("chat_id")), "message_id": int(item.get("message_id"))}
        except (TypeError, ValueError, AttributeError):
            continue
        key = (ref["chat_id"], ref["message_id"])
        if key in seen:
            continue
        seen.add(key)
        merged.append(ref)

    r=await c(PAYMENTS).update_one(
        {"owner_id":int(owner_id),"payment_id":str(payment_id)},
        {"$set":{"notification_messages":merged,"updated_at":datetime.now(timezone.utc)}},
    )
    return r.matched_count>0


async def get_payment_notification_messages(owner_id, payment_id):
    payment=await c(PAYMENTS).find_one(
        {"owner_id":int(owner_id),"payment_id":str(payment_id)},
        {"notification_messages":1},
    )
    return (payment or {}).get("notification_messages") or []

async def create_automatic_payment(owner_id,user_id,plan,gateway,transaction_id,gateway_payment_id="",stars_amount=None):
    now=datetime.now(timezone.utc)
    doc={
        "owner_id":int(owner_id),"payment_id":str(transaction_id),"user_id":int(user_id),
        "plan_id":plan["plan_id"],"plan":plan["name"],"amount":float(plan["price"]),
        "duration_text":plan["duration_text"],"duration_minutes":int(plan["duration_minutes"]),
        "group_id":str(plan.get("group_id") or ""),
        "target_chat_ids":[int(x) for x in (plan.get("target_chat_ids") or [])],
        "payment_method":gateway,"gateway_payment_id":str(gateway_payment_id or ""),
        "stars_amount":int(stars_amount) if stars_amount is not None else None,
        "status":"approved","admin_id":0,"processed_at":now,"created_at":now,"updated_at":now,
    }
    result=await c(PAYMENTS).update_one(
        {"owner_id":int(owner_id),"payment_id":str(transaction_id)},
        {"$setOnInsert":doc},upsert=True,
    )
    payment=await c(PAYMENTS).find_one({"owner_id":int(owner_id),"payment_id":str(transaction_id)})
    if payment is not None:
        payment["_created_now"] = result.upserted_id is not None
    return payment
async def get_payment(owner_id,payment_id): return await c(PAYMENTS).find_one({"owner_id":owner_id,"payment_id":payment_id})

async def record_payment_subscription_snapshot(owner_id, payment_id, join_date=None, expiry_date=None):
    """Store the subscription dates belonging to a successful payment.

    These snapshots keep Owner Payment History accurate even after the user
    later renews, expires, or changes subscriptions.
    """
    fields = {"updated_at": datetime.now(timezone.utc)}
    if join_date is not None:
        fields["join_date"] = join_date
    if expiry_date is not None:
        fields["expiry_date"] = expiry_date
    result = await c(PAYMENTS).update_one(
        {"owner_id": int(owner_id), "payment_id": str(payment_id)},
        {"$set": fields},
    )
    return result.modified_count > 0

async def get_owner_payment_history_page(page=0, per_page=10):
    """Return platform-wide approved clone payments, newest first.

    ``owner_id`` is the clone's data scope, so the caller can map it back to
    the exact seller/clone through seller_bots.
    """
    page = max(0, int(page or 0))
    per_page = max(1, min(50, int(per_page or 10)))
    query = {"status": "approved"}
    total = await c(PAYMENTS).count_documents(query)
    rows = await c(PAYMENTS).find(query).sort([("created_at", -1), ("updated_at", -1)]).skip(page * per_page).limit(per_page).to_list(length=per_page)
    return rows, total
async def pending_payments(owner_id): return await c(PAYMENTS).find({"owner_id":owner_id,"status":"pending"}).sort("created_at",-1).to_list(length=50)

async def payment_history_daily_pages(owner_id: int):
    """Return approved/rejected payments grouped by IST calendar date, newest day first."""
    rows = await c(PAYMENTS).find({
        "owner_id": int(owner_id),
        "status": {"$in": ["approved", "rejected"]},
    }).sort([("created_at", -1), ("updated_at", -1)]).to_list(length=None)

    ist = ZoneInfo("Asia/Kolkata")
    grouped = {}
    for row in rows:
        stamp = row.get("processed_at") or row.get("updated_at") or row.get("created_at")
        if isinstance(stamp, datetime):
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            local_stamp = stamp.astimezone(ist)
            day_key = local_stamp.strftime("%Y-%m-%d")
            row["_history_local_date"] = local_stamp.strftime("%d %B %Y")
            row["_history_local_time"] = local_stamp.strftime("%I:%M %p")
        else:
            # Legacy records without a usable timestamp are grouped under an
            # explicit unknown date rather than assigned an invented date.
            day_key = "unknown"
            row["_history_local_date"] = "Date unavailable"
            row["_history_local_time"] = "Time unavailable"
        grouped.setdefault(day_key, []).append(row)

    return list(grouped.items())

async def payment_history(owner_id): return await c(PAYMENTS).find({"owner_id":owner_id,"status":{"$in":["approved","rejected"]}}).sort("updated_at",-1).to_list(length=50)
async def set_payment_status(owner_id,payment_id,status,admin_id,admin_name=None):
    now=datetime.now(timezone.utc)
    r=await c(PAYMENTS).update_one(
        {
            "owner_id":owner_id,
            "payment_id":payment_id,
            "status":{"$in":["pending","processing"]},
        },
        {
            "$set":{
                "status":status,
                "admin_id":admin_id,
                "processed_by_name":admin_name,
                "processed_at":now,
                "approved_at": now if status == "approved" else None,
                "rejected_at": now if status == "rejected" else None,
                "updated_at":now,
            }
        },
    )
    return r.modified_count>0


async def claim_payment_for_processing(owner_id,payment_id,admin_id):
    now=datetime.now(timezone.utc)
    r=await c(PAYMENTS).update_one(
        {
            "owner_id":owner_id,
            "payment_id":payment_id,
            "status":"pending",
        },
        {
            "$set":{
                "status":"processing",
                "processing_admin_id":admin_id,
                "processing_started_at":now,
                "updated_at":now,
            }
        },
    )
    return r.modified_count>0


async def finalize_processed_payment(owner_id,payment_id,status,admin_id,admin_name=None):
    now=datetime.now(timezone.utc)
    r=await c(PAYMENTS).update_one(
        {
            "owner_id":owner_id,
            "payment_id":payment_id,
            "status":"processing",
        },
        {
            "$set":{
                "status":status,
                "admin_id":admin_id,
                "processed_by_name":admin_name,
                "processed_at":now,
                "approved_at": now if status == "approved" else None,
                "rejected_at": now if status == "rejected" else None,
                "updated_at":now,
            },
            "$unset":{
                "processing_admin_id":"",
                "processing_started_at":"",
                "processing_error":"",
            },
        },
    )
    return r.modified_count>0


async def release_processing_payment(owner_id,payment_id,error_message=""):
    now=datetime.now(timezone.utc)
    r=await c(PAYMENTS).update_one(
        {
            "owner_id":owner_id,
            "payment_id":payment_id,
            "status":"processing",
        },
        {
            "$set":{
                "status":"pending",
                "processing_error":str(error_message)[:500],
                "updated_at":now,
            },
            "$unset":{
                "processing_admin_id":"",
                "processing_started_at":"",
            },
        },
    )
    return r.modified_count>0


async def get_subscription(owner_id,user_id): return await c(SUBS).find_one({"owner_id":owner_id,"user_id":user_id})
async def activate_subscription(
    owner_id,
    user_id,
    plan_name,
    duration_minutes,
    amount=None,
    duration_text=None,
):
    now=datetime.now(timezone.utc)
    current=await get_subscription(owner_id,user_id)

    current_expiry=(current or {}).get("expiry_date")
    if current_expiry and current_expiry.tzinfo is None:
        current_expiry=current_expiry.replace(tzinfo=timezone.utc)
    elif current_expiry:
        current_expiry=current_expiry.astimezone(timezone.utc)

    # Renewal always starts from the remaining expiry when it is still active.
    # This prevents any already-paid remaining validity from being lost.
    if current and current.get("active") and current_expiry and current_expiry>now:
        base=current_expiry
    else:
        base=now

    added_minutes=int(duration_minutes)
    expiry=base+timedelta(minutes=added_minutes)

    previous_total_minutes=int((current or {}).get("total_duration_minutes") or 0)
    previous_total_paid=float((current or {}).get("total_paid") or 0)
    payment_amount=float(amount or 0)

    values={
        "plan":plan_name,
        "active":True,
        "expiry_date":expiry,
        "last_renewed_at":now,
        "last_added_minutes":added_minutes,
        "total_duration_minutes":previous_total_minutes+added_minutes,
        "total_paid":previous_total_paid+payment_amount,
        "removed_by_admin":False,
        "updated_at":now,
    }

    if amount is not None:
        values["amount"]=amount
        values["last_payment_amount"]=amount
    if duration_text is not None:
        values["duration_text"]=duration_text
        values["last_duration_text"]=duration_text

    if not current or not current.get("active") or not current_expiry or current_expiry<=now:
        values["start_date"]=now

    await c(SUBS).update_one(
        {"owner_id":owner_id,"user_id":user_id},
        {
            "$set":values,
            "$setOnInsert":{
                "owner_id":owner_id,
                "user_id":user_id,
                "created_at":now,
            },
        },
        upsert=True,
    )
    return expiry

async def fulfill_subscription_payment(
    owner_id,
    user_id,
    fulfillment_key,
    plan_name,
    duration_minutes,
    amount=None,
    duration_text=None,
):
    """Idempotently activate/extend one seller subscription payment.

    The fulfillment key is stored in the same MongoDB update that changes the
    expiry date. Webhook retries, recovery jobs, or duplicate admin callbacks
    therefore cannot add the same purchased duration twice.
    """
    now = datetime.now(timezone.utc)
    key = str(fulfillment_key or "").strip()
    if not key:
        raise ValueError("fulfillment_key is required")

    added_minutes = max(0, int(duration_minutes or 0))
    payment_amount = float(amount or 0)

    already_applied = {
        "$in": [key, {"$ifNull": ["$fulfillment_keys", []]}]
    }
    active_before = {
        "$and": [
            {"$eq": [{"$ifNull": ["$active", False]}, True]},
            {"$gt": [{"$ifNull": ["$expiry_date", now]}, now]},
        ]
    }
    base_expiry = {"$cond": [active_before, "$expiry_date", now]}
    # Use MongoDB's date + milliseconds arithmetic instead of $dateAdd.
    # This keeps the fulfillment pipeline compatible with older MongoDB
    # deployments while preserving the same renewal semantics.
    new_expiry = {
        "$add": [base_expiry, added_minutes * 60 * 1000]
    }

    set_fields = {
        "owner_id": int(owner_id),
        "user_id": int(user_id),
        "plan": {"$cond": [already_applied, {"$ifNull": ["$plan", plan_name]}, plan_name]},
        "active": {"$cond": [already_applied, {"$ifNull": ["$active", True]}, True]},
        "expiry_date": {"$cond": [already_applied, "$expiry_date", new_expiry]},
        "last_renewed_at": {"$cond": [already_applied, "$last_renewed_at", now]},
        "last_added_minutes": {"$cond": [already_applied, "$last_added_minutes", added_minutes]},
        "total_duration_minutes": {
            "$cond": [
                already_applied,
                {"$ifNull": ["$total_duration_minutes", 0]},
                {"$add": [{"$ifNull": ["$total_duration_minutes", 0]}, added_minutes]},
            ]
        },
        "total_paid": {
            "$cond": [
                already_applied,
                {"$ifNull": ["$total_paid", 0]},
                {"$add": [{"$ifNull": ["$total_paid", 0]}, payment_amount]},
            ]
        },
        "amount": {"$cond": [already_applied, "$amount", payment_amount]},
        "last_payment_amount": {"$cond": [already_applied, "$last_payment_amount", payment_amount]},
        "duration_text": {"$cond": [already_applied, "$duration_text", duration_text or ""]},
        "last_duration_text": {"$cond": [already_applied, "$last_duration_text", duration_text or ""]},
        "removed_by_admin": {"$cond": [already_applied, {"$ifNull": ["$removed_by_admin", False]}, False]},
        "start_date": {
            "$cond": [
                already_applied,
                {"$ifNull": ["$start_date", now]},
                {"$cond": [active_before, {"$ifNull": ["$start_date", now]}, now]},
            ]
        },
        "created_at": {"$ifNull": ["$created_at", now]},
        "updated_at": {"$cond": [already_applied, {"$ifNull": ["$updated_at", now]}, now]},
        "fulfillment_keys": {
            "$cond": [
                already_applied,
                {"$ifNull": ["$fulfillment_keys", []]},
                {"$concatArrays": [{"$ifNull": ["$fulfillment_keys", []]}, [key]]},
            ]
        },
        "last_fulfillment_key": {"$cond": [already_applied, "$last_fulfillment_key", key]},
    }

    result = await c(SUBS).find_one_and_update(
        {"owner_id": int(owner_id), "user_id": int(user_id)},
        [{"$set": set_fields}],
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return {
        "expiry_date": (result or {}).get("expiry_date"),
        "subscription": result or {},
        "fulfillment_key": key,
    }


async def get_user_plan_group_subscriptions(owner_id: int, user_id: int, limit=100):
    """Return every Plan Group subscription for a user, including expired ones.

    User Management is Plan Group based, so an expired record must remain
    selectable for an admin extension instead of being hidden as inactive.
    """
    return await c(PLAN_GROUP_SUBS).find({
        "owner_id": int(owner_id),
        "user_id": int(user_id),
    }).sort("expiry_date", -1).to_list(length=limit)


async def remove_plan_group_subscription(owner_id: int, user_id: int, group_id: str):
    """Deactivate one Plan Group and return only chats that are no longer covered.

    If the same chat belongs to another still-active Plan Group, that chat is
    deliberately excluded from the removal targets.
    """
    owner_id = int(owner_id)
    user_id = int(user_id)
    gid = str(group_id or "").strip()
    if not gid:
        return {"removed": False, "target_chat_ids": [], "group_id": gid}

    row = await c(PLAN_GROUP_SUBS).find_one({
        "owner_id": owner_id,
        "user_id": user_id,
        "group_id": gid,
        "active": True,
    })
    if not row:
        return {"removed": False, "target_chat_ids": [], "group_id": gid}

    now = datetime.now(timezone.utc)
    result = await c(PLAN_GROUP_SUBS).update_one(
        {
            "owner_id": owner_id,
            "user_id": user_id,
            "group_id": gid,
            "active": True,
        },
        {"$set": {
            "active": False,
            "removed_by_admin": True,
            "removed_at": now,
            "updated_at": now,
        }},
    )
    if not result.modified_count:
        return {"removed": False, "target_chat_ids": [], "group_id": gid}

    selected_targets = set()
    for value in row.get("target_chat_ids") or []:
        try:
            selected_targets.add(int(value))
        except (TypeError, ValueError):
            continue

    if not selected_targets:
        return {"removed": True, "target_chat_ids": [], "group_id": gid}

    now = datetime.now(timezone.utc)
    protected = await c(PLAN_GROUP_SUBS).find({
        "owner_id": owner_id,
        "user_id": user_id,
        "active": True,
        "expiry_date": {"$gt": now},
    }, {"target_chat_ids": 1}).to_list(length=5000)
    protected_targets = set()
    for active_row in protected:
        for value in active_row.get("target_chat_ids") or []:
            try:
                protected_targets.add(int(value))
            except (TypeError, ValueError):
                continue

    return {
        "removed": True,
        "target_chat_ids": sorted(selected_targets - protected_targets),
        "group_id": gid,
    }


async def get_plan_group_subscription(owner_id, user_id, group_id):
    """Return one user's subscription for one Plan Group only."""
    gid = str(group_id or "").strip()
    if not gid:
        return None
    return await c(PLAN_GROUP_SUBS).find_one({
        "owner_id": int(owner_id),
        "user_id": int(user_id),
        "group_id": gid,
    })


async def fulfill_plan_group_subscription(
    owner_id,
    user_id,
    fulfillment_key,
    group_id,
    plan_name,
    duration_minutes,
    amount=None,
    duration_text=None,
    target_chat_ids=None,
):
    """Idempotently activate/extend a subscription for one Plan Group.

    Plan Group subscriptions intentionally live in their own collection so a
    purchase for one target bundle can never extend the clone-wide subscription
    or another Plan Group. Repeating the same payment is also idempotent.
    """
    now = datetime.now(timezone.utc)
    gid = str(group_id or "").strip()
    key = str(fulfillment_key or "").strip()
    if not gid:
        raise ValueError("group_id is required for Plan Group subscription")
    if not key:
        raise ValueError("fulfillment_key is required")
    added_minutes = max(0, int(duration_minutes or 0))
    if added_minutes <= 0:
        raise ValueError("Subscription duration must be greater than zero")
    clean_targets = []
    for value in target_chat_ids or []:
        try:
            clean_targets.append(int(value))
        except (TypeError, ValueError):
            continue
    clean_targets = list(dict.fromkeys(clean_targets))
    payment_amount = float(amount or 0)

    already_applied = {
        "$in": [key, {"$ifNull": ["$fulfillment_keys", []]}]
    }
    active_before = {
        "$and": [
            {"$eq": [{"$ifNull": ["$active", False]}, True]},
            {"$gt": [{"$ifNull": ["$expiry_date", now]}, now]},
        ]
    }
    base_expiry = {"$cond": [active_before, "$expiry_date", now]}
    new_expiry = {"$add": [base_expiry, added_minutes * 60 * 1000]}

    set_fields = {
        "owner_id": int(owner_id),
        "user_id": int(user_id),
        "group_id": gid,
        "plan": {"$cond": [already_applied, {"$ifNull": ["$plan", plan_name]}, plan_name]},
        "active": {"$cond": [already_applied, {"$ifNull": ["$active", True]}, True]},
        "expiry_date": {"$cond": [already_applied, "$expiry_date", new_expiry]},
        "target_chat_ids": {"$cond": [already_applied, {"$ifNull": ["$target_chat_ids", clean_targets]}, clean_targets]},
        "last_renewed_at": {"$cond": [already_applied, "$last_renewed_at", now]},
        "last_added_minutes": {"$cond": [already_applied, "$last_added_minutes", added_minutes]},
        "total_duration_minutes": {
            "$cond": [already_applied, {"$ifNull": ["$total_duration_minutes", 0]}, {"$add": [{"$ifNull": ["$total_duration_minutes", 0]}, added_minutes]}]
        },
        "total_paid": {
            "$cond": [already_applied, {"$ifNull": ["$total_paid", 0]}, {"$add": [{"$ifNull": ["$total_paid", 0]}, payment_amount]}]
        },
        "amount": {"$cond": [already_applied, "$amount", payment_amount]},
        "last_payment_amount": {"$cond": [already_applied, "$last_payment_amount", payment_amount]},
        "duration_text": {"$cond": [already_applied, "$duration_text", duration_text or ""]},
        "last_duration_text": {"$cond": [already_applied, "$last_duration_text", duration_text or ""]},
        "removed_by_admin": {"$cond": [already_applied, {"$ifNull": ["$removed_by_admin", False]}, False]},
        "start_date": {
            "$cond": [already_applied, {"$ifNull": ["$start_date", now]}, {"$cond": [active_before, {"$ifNull": ["$start_date", now]}, now]}]
        },
        "created_at": {"$ifNull": ["$created_at", now]},
        "updated_at": {"$cond": [already_applied, {"$ifNull": ["$updated_at", now]}, now]},
        "fulfillment_keys": {
            "$cond": [already_applied, {"$ifNull": ["$fulfillment_keys", []]}, {"$concatArrays": [{"$ifNull": ["$fulfillment_keys", []]}, [key]]}]
        },
        "last_fulfillment_key": {"$cond": [already_applied, "$last_fulfillment_key", key]},
    }
    result = await c(PLAN_GROUP_SUBS).find_one_and_update(
        {"owner_id": int(owner_id), "user_id": int(user_id), "group_id": gid},
        [{"$set": set_fields}],
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return {
        "expiry_date": (result or {}).get("expiry_date"),
        "subscription": result or {},
        "fulfillment_key": key,
        "group_id": gid,
        "target_chat_ids": clean_targets,
    }


async def active_plan_group_subscriptions_for_chat(owner_id, user_id, chat_id):
    """True when this user has an active Plan Group containing this chat."""
    now = datetime.now(timezone.utc)
    return await c(PLAN_GROUP_SUBS).find_one({
        "owner_id": int(owner_id),
        "user_id": int(user_id),
        "active": True,
        "expiry_date": {"$gt": now},
        "target_chat_ids": int(chat_id),
    })


async def expired_plan_group_subscriptions(owner_id=None, limit=5000):
    now = datetime.now(timezone.utc)
    query = {"active": True, "expiry_date": {"$lte": now}}
    if owner_id is not None:
        query["owner_id"] = int(owner_id)
    return await c(PLAN_GROUP_SUBS).find(query).sort("expiry_date", 1).to_list(length=limit)


async def active_expiry_reminder_plan_group_subscriptions(owner_id, reminder_days: int, limit=5000):
    """Return active Plan Group subscriptions inside the reminder window."""
    days = max(0, int(reminder_days or 0))
    if days <= 0:
        return []
    now = datetime.now(timezone.utc)
    end = now + timedelta(days=days)
    return await c(PLAN_GROUP_SUBS).find({
        "owner_id": int(owner_id),
        "active": True,
        "expiry_date": {"$gt": now, "$lte": end},
    }).to_list(length=limit)


async def claim_plan_group_expiry_reminder(owner_id: int, user_id: int, group_id: str, expiry_date, stale_after_seconds=600):
    """Atomically claim one reminder for one Plan Group expiry."""
    now = datetime.now(timezone.utc)
    if expiry_date and expiry_date.tzinfo is None:
        expiry_date = expiry_date.replace(tzinfo=timezone.utc)
    key = expiry_date.isoformat() if expiry_date else ""
    if not key:
        return None
    stale_before = now - timedelta(seconds=int(stale_after_seconds))
    token = uuid4().hex
    result = await c(PLAN_GROUP_SUBS).find_one_and_update(
        {
            "owner_id": int(owner_id),
            "user_id": int(user_id),
            "group_id": str(group_id),
            "active": True,
            "expiry_date": expiry_date,
            "$or": [
                {"expiry_reminder_sent_for": {"$ne": key}},
                {"expiry_reminder_sent_for": {"$exists": False}},
            ],
            "$and": [{"$or": [
                {"expiry_reminder_claimed_at": {"$lt": stale_before}},
                {"expiry_reminder_claimed_at": {"$exists": False}},
            ]}],
        },
        {"$set": {"expiry_reminder_claim_token": token, "expiry_reminder_claimed_at": now}},
        return_document=ReturnDocument.AFTER,
    )
    return token if result else None


async def complete_plan_group_expiry_reminder(owner_id: int, user_id: int, group_id: str, token: str, expiry_date) -> bool:
    now = datetime.now(timezone.utc)
    if expiry_date and expiry_date.tzinfo is None:
        expiry_date = expiry_date.replace(tzinfo=timezone.utc)
    key = expiry_date.isoformat() if expiry_date else ""
    result = await c(PLAN_GROUP_SUBS).update_one(
        {"owner_id": int(owner_id), "user_id": int(user_id), "group_id": str(group_id), "expiry_reminder_claim_token": str(token), "expiry_date": expiry_date},
        {"$set": {"expiry_reminder_sent_for": key, "expiry_reminder_sent_at": now}, "$unset": {"expiry_reminder_claim_token": "", "expiry_reminder_claimed_at": ""}},
    )
    return result.modified_count > 0


async def release_plan_group_expiry_reminder(owner_id: int, user_id: int, group_id: str, token: str, error=None) -> bool:
    fields = {"$unset": {"expiry_reminder_claim_token": "", "expiry_reminder_claimed_at": ""}}
    if error:
        fields["$set"] = {"expiry_reminder_last_error": str(error), "expiry_reminder_last_error_at": datetime.now(timezone.utc)}
    result = await c(PLAN_GROUP_SUBS).update_one(
        {"owner_id": int(owner_id), "user_id": int(user_id), "group_id": str(group_id), "expiry_reminder_claim_token": str(token)},
        fields,
    )
    return result.modified_count > 0


async def expire_plan_group_subscription(owner_id, user_id, group_id, expected_expiry=None):
    query = {
        "owner_id": int(owner_id),
        "user_id": int(user_id),
        "group_id": str(group_id),
        "active": True,
    }
    if expected_expiry is not None:
        query["expiry_date"] = expected_expiry
    now = datetime.now(timezone.utc)
    result = await c(PLAN_GROUP_SUBS).update_one(
        query,
        {"$set": {"active": False, "expired_at": now, "updated_at": now}}
    )
    if result.modified_count > 0:
        return True

    # Some legacy Mongo rows may have a normalized/different datetime value.
    # Fall back to the same owner/user/group only when its stored expiry is due.
    # This prevents the expired row staying active and triggering ban/unban on
    # every 60-second worker scan.
    fallback = await c(PLAN_GROUP_SUBS).update_one(
        {
            "owner_id": int(owner_id),
            "user_id": int(user_id),
            "group_id": str(group_id),
            "active": True,
            "expiry_date": {"$lte": now},
        },
        {"$set": {"active": False, "expired_at": now, "updated_at": now}},
    )
    return fallback.modified_count > 0


async def claim_plan_group_expiry_notification(owner_id, user_id, group_id, expected_expiry=None, stale_after_seconds=900):
    """Atomically claim the one-time expiry notice without blocking removal retries."""
    now = datetime.now(timezone.utc)
    query = {
        "owner_id": int(owner_id),
        "user_id": int(user_id),
        "group_id": str(group_id),
        "expiry_notification_sent_for": {"$ne": expected_expiry},
        "$or": [
            {"expiry_notification_claimed_at": {"$exists": False}},
            {"expiry_notification_claimed_at": None},
            {"expiry_notification_claimed_at": {"$lte": now - timedelta(seconds=stale_after_seconds)}},
        ],
    }
    if expected_expiry is not None:
        query["expiry_date"] = expected_expiry
    token = str(uuid4())
    result = await c(PLAN_GROUP_SUBS).update_one(
        query,
        {"$set": {
            "expiry_notification_claim_token": token,
            "expiry_notification_claimed_at": now,
            "updated_at": now,
        }},
    )
    return token if result.modified_count else None


async def complete_plan_group_expiry_notification(owner_id, user_id, group_id, expected_expiry, token):
    query = {
        "owner_id": int(owner_id), "user_id": int(user_id),
        "group_id": str(group_id), "expiry_notification_claim_token": str(token),
    }
    if expected_expiry is not None:
        query["expiry_date"] = expected_expiry
    result = await c(PLAN_GROUP_SUBS).update_one(
        query,
        {"$set": {
            "expiry_notification_sent_for": expected_expiry,
            "expiry_notification_sent_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        }, "$unset": {
            "expiry_notification_claim_token": "",
            "expiry_notification_claimed_at": "",
        }},
    )
    return result.modified_count > 0


async def release_plan_group_expiry_notification(owner_id, user_id, group_id, expected_expiry, token, error=None):
    query = {
        "owner_id": int(owner_id), "user_id": int(user_id),
        "group_id": str(group_id), "expiry_notification_claim_token": str(token),
    }
    if expected_expiry is not None:
        query["expiry_date"] = expected_expiry
    update = {"$unset": {
        "expiry_notification_claim_token": "",
        "expiry_notification_claimed_at": "",
    }, "$set": {"updated_at": datetime.now(timezone.utc)}}
    if error:
        update["$set"]["expiry_notification_last_error"] = str(error)[:500]
    await c(PLAN_GROUP_SUBS).update_one(query, update)


async def active_subscriptions(owner_id, limit=5000):
    now=datetime.now(timezone.utc)
    return await c(SUBS).find({
        "owner_id":owner_id,
        "active":True,
        "expiry_date":{"$gt":now},
    }).to_list(length=limit)


async def expired_subscriptions(owner_id):
    now=datetime.now(timezone.utc); return await c(SUBS).find({"owner_id":owner_id,"active":True,"expiry_date":{"$lte":now}}).to_list(length=500)


async def active_expiry_reminder_subscriptions(owner_id, reminder_days: int, limit=5000):
    """Return active subscriptions whose expiry is inside the configured reminder window."""
    days = max(0, int(reminder_days or 0))
    if days <= 0:
        return []
    now = datetime.now(timezone.utc)
    end = now + timedelta(days=days)
    return await c(SUBS).find({
        "owner_id": int(owner_id),
        "active": True,
        "expiry_date": {"$gt": now, "$lte": end},
    }).to_list(length=limit)


async def claim_expiry_reminder(owner_id: int, user_id: int, expiry_date, stale_after_seconds=600):
    """Atomically claim one reminder for a specific subscription expiry."""
    now = datetime.now(timezone.utc)
    if expiry_date and expiry_date.tzinfo is None:
        expiry_date = expiry_date.replace(tzinfo=timezone.utc)
    key = expiry_date.isoformat() if expiry_date else ""
    if not key:
        return None
    stale_before = now - timedelta(seconds=int(stale_after_seconds))
    token = uuid4().hex
    result = await c(SUBS).find_one_and_update(
        {
            "owner_id": int(owner_id),
            "user_id": int(user_id),
            "active": True,
            "expiry_date": expiry_date,
            "$or": [
                {"expiry_reminder_sent_for": {"$ne": key}},
                {"expiry_reminder_sent_for": {"$exists": False}},
            ],
            "$and": [
                {
                    "$or": [
                        {"expiry_reminder_claimed_at": {"$lt": stale_before}},
                        {"expiry_reminder_claimed_at": {"$exists": False}},
                    ]
                }
            ],
        },
        {
            "$set": {
                "expiry_reminder_claim_token": token,
                "expiry_reminder_claimed_at": now,
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    return token if result else None


async def complete_expiry_reminder(owner_id: int, user_id: int, token: str, expiry_date) -> bool:
    now = datetime.now(timezone.utc)
    if expiry_date and expiry_date.tzinfo is None:
        expiry_date = expiry_date.replace(tzinfo=timezone.utc)
    key = expiry_date.isoformat() if expiry_date else ""
    result = await c(SUBS).update_one(
        {
            "owner_id": int(owner_id),
            "user_id": int(user_id),
            "expiry_reminder_claim_token": str(token),
            "expiry_date": expiry_date,
        },
        {
            "$set": {
                "expiry_reminder_sent_for": key,
                "expiry_reminder_sent_at": now,
            },
            "$unset": {
                "expiry_reminder_claim_token": "",
                "expiry_reminder_claimed_at": "",
            },
        },
    )
    return result.modified_count > 0


async def release_expiry_reminder(owner_id: int, user_id: int, token: str):
    await c(SUBS).update_one(
        {
            "owner_id": int(owner_id),
            "user_id": int(user_id),
            "expiry_reminder_claim_token": str(token),
        },
        {
            "$unset": {
                "expiry_reminder_claim_token": "",
                "expiry_reminder_claimed_at": "",
            }
        },
    )


async def mark_expired(owner_id,user_id): await c(SUBS).update_one({"owner_id":owner_id,"user_id":user_id},{"$set":{"active":False,"updated_at":datetime.now(timezone.utc)}})


async def register_referral(owner_id:int, referrer_user_id:int, referred_user_id:int):
    if not referrer_user_id or not referred_user_id or referrer_user_id == referred_user_id:
        return {"created":False,"reason":"invalid"}

    existing = await c(REFERRALS).find_one(
        {"owner_id":owner_id,"referred_user_id":referred_user_id}
    )
    if existing:
        return {"created":False,"reason":"already_registered","record":existing}

    now = datetime.now(timezone.utc)
    doc = {
        "owner_id":owner_id,
        "referrer_user_id":int(referrer_user_id),
        "referred_user_id":int(referred_user_id),
        "rewarded":False,
        "created_at":now,
        "updated_at":now,
    }
    await c(REFERRALS).insert_one(doc)
    return {"created":True,"record":doc}


async def count_successful_referrals(owner_id:int, referrer_user_id:int):
    return await c(REFERRALS).count_documents(
        {
            "owner_id":owner_id,
            "referrer_user_id":int(referrer_user_id),
            "rewarded":True,
        }
    )


async def count_all_referrals(owner_id:int, referrer_user_id:int):
    return await c(REFERRALS).count_documents(
        {
            "owner_id":owner_id,
            "referrer_user_id":int(referrer_user_id),
        }
    )


async def mark_referral_rewarded(
    owner_id:int,
    referred_user_id:int,
    payment_id:str|None=None,
):
    """Atomically claim a referral reward without marking it completed yet."""
    now = datetime.now(timezone.utc)
    return await c(REFERRALS).find_one_and_update(
        {
            "owner_id":owner_id,
            "referred_user_id":int(referred_user_id),
            "rewarded":False,
            "reward_status":{"$nin":["processing","rewarded"]},
        },
        {
            "$set":{
                "reward_status":"processing",
                "reward_payment_id":str(payment_id) if payment_id else None,
                "reward_claimed_at":now,
                "updated_at":now,
            },
            "$inc":{"reward_attempts":1},
        },
        return_document=ReturnDocument.AFTER,
    )


async def finalize_referral_reward(
    owner_id:int,
    referred_user_id:int,
    payment_id:str|None=None,
):
    now = datetime.now(timezone.utc)
    query = {
        "owner_id":owner_id,
        "referred_user_id":int(referred_user_id),
        "rewarded":False,
        "reward_status":"processing",
    }
    if payment_id:
        query["reward_payment_id"] = str(payment_id)

    result = await c(REFERRALS).update_one(
        query,
        {
            "$set":{
                "rewarded":True,
                "reward_status":"rewarded",
                "rewarded_at":now,
                "updated_at":now,
            },
            "$unset":{"reward_error":""},
        },
    )
    return result.modified_count == 1


async def release_referral_reward(
    owner_id:int,
    referred_user_id:int,
    error:str,
    payment_id:str|None=None,
):
    now = datetime.now(timezone.utc)
    query = {
        "owner_id":owner_id,
        "referred_user_id":int(referred_user_id),
        "rewarded":False,
        "reward_status":"processing",
    }
    if payment_id:
        query["reward_payment_id"] = str(payment_id)

    result = await c(REFERRALS).update_one(
        query,
        {
            "$set":{
                "reward_status":"failed",
                "reward_error":str(error)[:500],
                "reward_failed_at":now,
                "updated_at":now,
            }
        },
    )
    return result.modified_count == 1


async def stats(owner_id):
    """Return a complete seller/clone-bot statistics snapshot.

    Backward-compatible keys (``users``, ``active``, ``plans``, ``channels``,
    ``pending`` and ``revenue``) are preserved for older dashboard callers.
    """
    owner_id = int(owner_id)
    now = datetime.now(timezone.utc)

    settings = await c(SETTINGS).find_one({"owner_id": owner_id}) or {}
    timezone_name = settings.get("timezone") or "Asia/Kolkata"
    try:
        local_tz = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        local_tz = ZoneInfo("Asia/Kolkata")

    local_now = now.astimezone(local_tz)
    local_day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    day_start_utc = local_day_start.astimezone(timezone.utc)
    local_month_start = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_start_utc = local_month_start.astimezone(timezone.utc)

    active_subscription_query = {
        "owner_id": owner_id,
        "active": True,
        "expiry_date": {"$gt": now},
    }
    active_today_query = {
        "owner_id": owner_id,
        "updated_at": {"$gte": day_start_utc},
    }

    total_revenue_pipeline = [
        {"$match": {"owner_id": owner_id, "status": "approved"}},
        {"$group": {"_id": None, "total": {"$sum": {"$convert": {
            "input": "$amount", "to": "double", "onError": 0, "onNull": 0,
        }}}}},
    ]
    today_revenue_pipeline = [
        {"$match": {
            "owner_id": owner_id,
            "status": "approved",
            "$expr": {"$gte": [
                {"$ifNull": ["$processed_at", {"$ifNull": ["$updated_at", "$created_at"]}]},
                day_start_utc,
            ]},
        }},
        {"$group": {"_id": None, "total": {"$sum": {"$convert": {
            "input": "$amount", "to": "double", "onError": 0, "onNull": 0,
        }}}}},
    ]
    monthly_revenue_pipeline = [
        {"$match": {
            "owner_id": owner_id,
            "status": "approved",
            "$expr": {"$gte": [
                {"$ifNull": ["$processed_at", {"$ifNull": ["$updated_at", "$created_at"]}]},
                month_start_utc,
            ]},
        }},
        {"$group": {"_id": None, "total": {"$sum": {"$convert": {
            "input": "$amount", "to": "double", "onError": 0, "onNull": 0,
        }}}}},
    ]

    # Use the same seller-level active-subscriber source used by Seller Search /
    # Seller Profile so every dashboard surface shows exactly the same number.
    # This includes normal subscriptions + Plan Group subscriptions across the
    # seller's clone bots, de-duplicated by Telegram user ID and excluding expired records.
    from database.seller_subscriptions import seller_active_subscriber_count

    (
        total_users,
        active_users_today,
        active_subscribers,
        plans,
        channels,
        pending,
        total_revenue_rows,
        today_revenue_rows,
        monthly_revenue_rows,
    ) = await asyncio.gather(
        c(USERS).count_documents({"owner_id": owner_id}),
        c(USERS).count_documents(active_today_query),
        seller_active_subscriber_count(owner_id),
        c(PLANS).count_documents({"owner_id": owner_id}),
        c(CHANNELS).count_documents({"owner_id": owner_id, "active": True}),
        c(PAYMENTS).count_documents({"owner_id": owner_id, "status": "pending"}),
        c(PAYMENTS).aggregate(total_revenue_pipeline).to_list(length=1),
        c(PAYMENTS).aggregate(today_revenue_pipeline).to_list(length=1),
        c(PAYMENTS).aggregate(monthly_revenue_pipeline).to_list(length=1),
    )

    total_revenue = float(total_revenue_rows[0].get("total", 0) or 0) if total_revenue_rows else 0.0
    today_revenue = float(today_revenue_rows[0].get("total", 0) or 0) if today_revenue_rows else 0.0
    monthly_revenue = float(monthly_revenue_rows[0].get("total", 0) or 0) if monthly_revenue_rows else 0.0

    return {
        "users": int(total_users),
        "total_users": int(total_users),
        "active_users_today": int(active_users_today),
        "active_subscribers": int(active_subscribers),
        "active": int(active_subscribers),
        "plans": int(plans),
        "channels": int(channels),
        "pending": int(pending),
        "today_revenue": today_revenue,
        "monthly_revenue": monthly_revenue,
        "total_revenue": total_revenue,
        "revenue": total_revenue,
    }

async def reset_business_welcome(owner_id:int, account_user_id:int, peer_user_id:int):
    """Forget the first-contact claim so the next incoming message receives welcome again."""
    result = await c(BUSINESS_CONTACTS).delete_one({
        "owner_id": int(owner_id),
        "account_user_id": int(account_user_id),
        "peer_user_id": int(peer_user_id),
    })
    return bool(result.deleted_count)


async def reset_business_welcome_for_peer(owner_id:int, peer_user_id:int):
    """Reset all first-contact keys for one Official Business customer.

    Older releases used either the seller owner id or the Telegram Business
    account id as ``account_user_id``. Deleting all matching variants prevents a
    stale legacy row from suppressing the next welcome after chat history clear.
    """
    result = await c(BUSINESS_CONTACTS).delete_many({
        "owner_id": int(owner_id),
        "peer_user_id": int(peer_user_id),
    })
    return int(result.deleted_count or 0)
