import os
import asyncio
import io
import logging
import re
import time
from html import escape
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update, InputFile
from telegram.ext import ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters
from telegram.error import RetryAfter, TelegramError

from database.admins import is_admin, get_all_admins
from database.payments import count_pending_payments, total_revenue
from database.seller_bots import (
    get_bot, get_bots, get_management_bots, get_bot_by_bot_id, get_all_active_bots,
    total_bots, clone_bot_runtime_counts, set_bot_active, get_decrypted_bot_token, mark_bot_suspended,
    restore_bot_from_suspension, clear_bot_suspension_marker,
)
from database.seller_data import (
    stats as seller_stats,
    get_channels as get_seller_channels,
    save_owner_access_invite_link,
)
from database.seller_referrals import seller_referral_stats
from database.sellers import (
    get_all_sellers,
    get_or_create_seller,
    get_seller,
    find_seller_by_identifier,
    suspend_seller,
    total_sellers,
    unsuspend_seller,
)
from database.users import total_users, users_collection
from services.bot_manager import bot_manager
from services.clone_backup import create_clone_backup
from services.conversation_monitor import monitoring_status_text
from database.seller_subscriptions import effective_plan, seller_usage, seller_active_subscriber_count, clone_active_subscriber_count
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from database.mongo import get_database
from utils.performance import performance_runtime

logger = logging.getLogger(__name__)


def home_button():
    return [InlineKeyboardButton("⬅ Main Menu", callback_data="main_home")]


def owner_dashboard_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("👥 Users Management", callback_data="admin_users"),
            InlineKeyboardButton("🏪 Seller Management", callback_data="main_owner_sellers"),
        ],
        [InlineKeyboardButton("💼 Subscription Management", callback_data="sub_mgmt_home")],
        [
            InlineKeyboardButton("📢 Broadcast", callback_data="owner_broadcast_menu"),
            InlineKeyboardButton("📊 Main Statistics", callback_data="admin_stats"),
        ],
        [
            InlineKeyboardButton("💾 Backup & Restore", callback_data="owner_backup_restore"),
            InlineKeyboardButton("🧾 Audit Logs", callback_data="owner_audit"),
        ],
        [InlineKeyboardButton("🌐 Official Links Settings", callback_data="official_settings")],
        [InlineKeyboardButton("🏷 Branding", callback_data="sub_mgmt_branding")],
        [InlineKeyboardButton("🤖 Clone Bot Backup", callback_data="main_owner_clone_backups")],
        [InlineKeyboardButton("🛰 Conversation Monitoring", callback_data="main_owner_conversation_monitor")],
        [InlineKeyboardButton("🩺 Health Monitoring", callback_data="owner_health")],
        [InlineKeyboardButton("⚡ Performance Monitor", callback_data="owner_performance")],
        [InlineKeyboardButton("📜 Terms & Policy", callback_data="owner_terms_policy")],
        [InlineKeyboardButton("🆘 Owner Help", callback_data="main_help")],
    ])


def seller_dashboard_keyboard(record=None):
    """Single seller control centre used by /dashboard."""
    rows = []

    if record:
        active = bool(record.get("active"))
        rows.extend([
            [InlineKeyboardButton("👤 Profile", callback_data="main_seller_profile")],
            [InlineKeyboardButton("🤖 My Bot", callback_data="seller_my_bot")],
            [
                InlineKeyboardButton(
                    "⏸ Pause Bot" if active else "▶️ Resume Bot",
                    callback_data="seller_pause" if active else "seller_resume",
                )
            ],
            [InlineKeyboardButton("🔄 Replace Token", callback_data="seller_replace")],
            [InlineKeyboardButton("🗑 Remove Bot", callback_data="seller_remove")],
            [InlineKeyboardButton("💼 Business Automation", callback_data="seller_business")],
            [InlineKeyboardButton("💳 Buy / Change Plan", callback_data="seller_upgrade_plan_home")],
            [InlineKeyboardButton("📊 View Current Plan", callback_data="seller_current_plan")],
            [InlineKeyboardButton("📜 Plan History", callback_data="seller_plan_history")],
        ])
    else:
        rows.append([InlineKeyboardButton("👤 Profile", callback_data="main_seller_profile")])
        rows.append([
            InlineKeyboardButton("➕ Create / Connect Clone Bot", callback_data="seller_connect")
        ])
        rows.append([InlineKeyboardButton("💼 Business Automation", callback_data="seller_business")])
        rows.extend([
            [InlineKeyboardButton("💳 Buy / Change Plan", callback_data="seller_upgrade_plan_home")],
            [InlineKeyboardButton("📊 View Current Plan", callback_data="seller_current_plan")],
            [InlineKeyboardButton("📜 Plan History", callback_data="seller_plan_history")],
        ])

    rows.extend([
        [InlineKeyboardButton("🌐 Official Links", callback_data="official_links_open")],
        [InlineKeyboardButton("🆘 Seller Help", callback_data="main_help")],
        home_button(),
    ])
    return InlineKeyboardMarkup(rows)


async def owner_dashboard_text():
    async def build():
        sellers, users, pending, revenue, bot_counts = await asyncio.gather(
            total_sellers(),
            total_users(),
            count_pending_payments(),
            total_revenue(),
            clone_bot_runtime_counts(),
        )
        return sellers, users, pending, revenue, bot_counts

    # Keep the dashboard values consistent with the current database state.
    # The clone-bot breakdown is calculated as Configured = Running + Offline/Error.
    sellers, users, pending, revenue, bot_counts = await build()

    return (
        "👑 Owner Dashboard\n\n"
        "Platform overview:\n\n"
        f"🏪 Total Sellers: {sellers}\n"
        "🤖 Clone Bots\n"
        f"• Configured: {bot_counts['configured']}\n"
        f"• Running: 🟢 {bot_counts['running']}\n"
        f"• Offline/Error: 🔴 {bot_counts['offline_error']}\n"
        f"👥 Main Bot Users: {users}\n"
        f"📨 Pending Main Payments: {pending}\n"
        f"💰 Main Bot Revenue: ₹{revenue:g}\n\n"
        "Use the controls below to manage the complete platform."
    )


async def seller_dashboard_text(user_id: int):
    """Seller dashboard summary across all active clone bots.

    Never resolve a seller dashboard through ``get_bot(user_id)`` because that
    returns one arbitrary/first clone in a multi-clone account.
    """
    records = await get_bots(user_id)
    records = [r for r in records if r.get("active") and r.get("status") != "removed"]
    if not records:
        return (
            "🏪 Seller Dashboard\n\n"
            "No clone bot connected yet.\n\n"
            "Tap “Create / Connect clone Bot”, create a bot from @BotFather, "
            "then send its token securely."
        ), None

    db = get_database()
    total = {"users": 0, "plans": 0, "channels": 0, "pending": 0, "revenue": 0.0}
    lines = []
    for index, record in enumerate(records, 1):
        scope = int(record.get("data_owner_id") or user_id)
        users = await db["seller_users"].count_documents({"owner_id": scope})
        plans = await db["seller_plans"].count_documents({"owner_id": scope})
        channels = await db["seller_channels"].count_documents({"owner_id": scope, "active": {"$ne": False}})
        pending = await db["seller_payments"].count_documents({"owner_id": scope, "status": "pending"})
        rows = await db["seller_payments"].aggregate([
            {"$match": {"owner_id": scope, "status": "approved"}},
            {"$group": {"_id": None, "total": {"$sum": {"$ifNull": ["$amount", 0]}}}},
        ]).to_list(length=1)
        revenue = float(rows[0].get("total", 0) or 0) if rows else 0.0
        total["users"] += users; total["plans"] += plans; total["channels"] += channels
        total["pending"] += pending; total["revenue"] += revenue
        lines.append(
            f"• Clone {index}: @{record.get('bot_username','-')} — "
            f"{'🟢 Active' if record.get('active') else '⏸ Paused'}"
        )

    return (
        "🏪 Seller Dashboard\n\n"
        f"🤖 Connected Clone Bots: {len(records)}\n"
        + "\n".join(lines)
        + "\n\n"
        f"👥 Total Users: {total['users']}\n"
        f"📦 Plans: {total['plans']}\n"
        f"📢 Channels/Groups: {total['channels']}\n"
        f"📨 Pending Payments: {total['pending']}\n"
        f"💰 Total Revenue: ₹{total['revenue']:g}\n\n"
        "Open a clone bot and send /admin for clone-specific controls."
    ), records[0]


def _aware_utc(value):
    if not value:
        return None
    if getattr(value, "tzinfo", None) is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _limit_display(value):
    try:
        number=int(value)
    except (TypeError, ValueError):
        return str(value)
    return "Unlimited" if number < 0 else f"{number:,}"


async def seller_profile_text(user):
    owner_id=int(user.id)
    seller=await get_or_create_seller(user)
    records=await get_bots(owner_id)
    records=[r for r in records if r.get("active") and r.get("status") != "removed"]
    record=records[0] if records else None
    plan,assignment=await effective_plan(owner_id)
    usage=await seller_usage(owner_id)
    db=get_database()
    child_stats={"users":0,"pending":0,"revenue":0.0}
    for clone in records:
        scope=int(clone.get("data_owner_id") or owner_id)
        child_stats["users"] += await db["seller_users"].count_documents({"owner_id":scope})
        child_stats["pending"] += await db["seller_payments"].count_documents({"owner_id":scope,"status":"pending"})
        rows=await db["seller_payments"].aggregate([
            {"$match":{"owner_id":scope,"status":"approved"}},
            {"$group":{"_id":None,"total":{"$sum":{"$ifNull":["$amount",0]}}}},
        ]).to_list(length=1)
        child_stats["revenue"] += float(rows[0].get("total",0) or 0) if rows else 0.0

    expiry=_aware_utc((assignment or {}).get("expiry_date"))
    now=datetime.now(timezone.utc)
    if expiry and expiry>now:
        remaining=expiry-now
        remaining_text=f"{remaining.days}d {remaining.seconds//3600}h {(remaining.seconds%3600)//60}m"
        expiry_text=expiry.strftime("%d %b %Y, %I:%M %p UTC")
        plan_status="✅ Active"
    elif plan.get("plan_id")=="free" or str(plan.get("name","")).lower()=="free":
        remaining_text="No expiry"
        expiry_text="No expiry"
        plan_status="🆓 Free Plan"
    else:
        remaining_text="Expired"
        expiry_text=expiry.strftime("%d %b %Y, %I:%M %p UTC") if expiry else "-"
        plan_status="❌ Expired"

    joined=_aware_utc(seller.get("created_at"))
    joined_text=joined.strftime("%d %b %Y") if joined else "-"
    username=f"@{seller.get('username')}" if seller.get('username') else "Not set"
    name=seller.get("first_name") or user.first_name or "Unknown"

    limits=[
        ("🤖 Clone Bots",usage.get("bot_count",0),plan.get("bot_limit",1)),
        ("👥 Active Subscribers",usage.get("active_subscriber_count",0),plan.get("active_subscriber_limit",25)),
        ("📢 Channels / Groups",usage.get("channel_count",0),plan.get("channel_limit",1)),
        ("📦 Subscription Plans",usage.get("plan_count",0),plan.get("plan_limit",2)),
    ]
    limit_lines=[]
    warning_lines=[]
    for label,used,limit in limits:
        limit_lines.append(f"{label}: {used:,} / {_limit_display(limit)}")
        try:
            numeric_limit=int(limit)
            if numeric_limit>=0 and numeric_limit>0:
                percent=(used/numeric_limit)*100
                if used>=numeric_limit:
                    warning_lines.append(f"⚠️ {label} limit reached")
                elif percent>=80:
                    warning_lines.append(f"⚠️ {label} usage: {percent:.0f}%")
        except (TypeError,ValueError,ZeroDivisionError):
            pass

    bot_username=(f"{len(records)} active clone bot(s)" if records else "Not connected")
    bot_status=("🟢 Active" if records else "⏸ Paused / Not connected")
    runtime="Multiple runtimes" if len(records)>1 else ((record or {}).get("runtime_status","-"))

    text=(
        "👤 Seller Profile\n\n"
        f"🆔 Seller ID: {owner_id}\n"
        f"👤 Name: {name}\n"
        f"📝 Username: {username}\n"
        f"📅 Joined: {joined_text}\n\n"
        "💎 Seller Plan\n"
        f"Plan: {plan.get('name','Free')}\n"
        f"Status: {plan_status}\n"
        f"Expiry: {expiry_text}\n"
        f"Remaining: {remaining_text}\n\n"
        "📊 Usage & Limitations\n"
        + "\n".join(limit_lines)
        + "\n\n🤖 Clone Bot\n"
        f"Bot: {bot_username}\n"
        f"Status: {bot_status}\n"
        f"Runtime: {runtime}\n\n"
        "💼 Business Summary\n"
        f"👥 Total Users: {child_stats.get('users',0):,}\n"
        f"📨 Pending Payments: {child_stats.get('pending',0):,}\n"
        f"💰 Revenue: ₹{child_stats.get('revenue',0):g}"
    )
    if warning_lines:
        text += "\n\n" + "\n".join(warning_lines)
    return text,record


async def dashboard_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id

    if await is_admin(user_id):
        await update.effective_message.reply_text(
            await owner_dashboard_text(),
            reply_markup=owner_dashboard_keyboard(),
        )
        return

    await get_or_create_seller(update.effective_user)
    text, record = await seller_dashboard_text(user_id)
    await update.effective_message.reply_text(
        text,
        reply_markup=seller_dashboard_keyboard(record),
    )


async def owner_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update.effective_user.id):
        await update.effective_message.reply_text("❌ Owner access only.")
        return
    await update.effective_message.reply_text(
        await owner_dashboard_text(),
        reply_markup=owner_dashboard_keyboard(),
    )


async def mybots_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await get_or_create_seller(update.effective_user)
    text, record = await seller_dashboard_text(update.effective_user.id)
    await update.effective_message.reply_text(
        text,
        reply_markup=seller_dashboard_keyboard(record),
    )


async def seller_management_menu(query):
    total = await total_sellers()
    await query.edit_message_text(
        "🏪 Seller Management\n\n"
        f"Total Sellers: {total}\n\n"
        "Search a seller by Seller ID, @username, Clone Bot username, or Clone Bot ID, or open the seller list.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔍 Search Seller", callback_data="main_seller_search")],
            [InlineKeyboardButton("📋 Seller List", callback_data="main_seller_list")],
            [InlineKeyboardButton("💎 Premium Users", callback_data="main_seller_premium")],
            [InlineKeyboardButton("⬅ Owner Dashboard", callback_data="main_owner_dashboard")],
        ]),
    )


async def list_sellers(query):
    sellers = await get_all_sellers()

    if not sellers:
        await query.edit_message_text(
            "🏪 Seller List\n\nNo sellers registered yet.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅ Seller Management", callback_data="main_owner_sellers")]
            ]),
        )
        return

    lines = [f"📋 Seller List\n\nTotal Sellers: {len(sellers)}\n"]
    keyboard = []

    for seller in sellers[:40]:
        owner_id = int(seller["owner_id"])
        record = await get_bot(owner_id)
        name = seller.get("first_name") or seller.get("username") or str(owner_id)
        status = "🚫 Suspended" if seller.get("suspended") else "🟢 Active"
        bot_name = f"@{record.get('bot_username')}" if record else "No bot"

        lines.append(f"• {name} — {owner_id}\n  {status} | {bot_name}")
        keyboard.append([
            InlineKeyboardButton(
                f"👤 {name[:24]}",
                callback_data=f"main_seller_view_{owner_id}",
            )
        ])

    keyboard.append([InlineKeyboardButton("⬅ Seller Management", callback_data="main_owner_sellers")])
    await query.edit_message_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def list_premium_sellers(query, page: int = 0):
    """Show sellers who bought a paid plan after their effective plan became Free.

    The subscription history is the source of truth for manual approvals.
    Verified gateway/Stars purchase records are also checked so a paid
    purchase remains discoverable while activation is scheduled or awaiting
    the seller's plan-change decision.
    """
    if not await is_admin(query.from_user.id):
        await query.edit_message_text("❌ Owner access only.")
        return

    db = get_database()
    candidates = {}

    history_filter = {
        "action": "plan_assigned",
        "previous_plan": {"$regex": "^free$", "$options": "i"},
        "new_plan": {"$nin": [None, "", "free", "Free"]},
        "$or": [
            {"$and": [
                {"source": "payment"},
                {"amount": {"$gt": 0}},
            ]},
            {"source": {"$regex": "^(gateway:|telegram_stars:)", "$options": "i"}},
        ],
    }
    history_rows = await db["seller_plan_history"].aggregate([
        {"$match": history_filter},
        {"$sort": {"created_at": -1, "_id": -1}},
        {"$group": {"_id": "$owner_id", "purchase": {"$first": "$$ROOT"}}},
    ]).to_list(length=None)

    for grouped in history_rows:
        row = grouped.get("purchase") or {}
        try:
            owner_id = int(row.get("owner_id"))
        except (TypeError, ValueError):
            continue
        stamp = row.get("created_at")
        if not isinstance(stamp, datetime):
            continue
        stamp = stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)
        candidates.setdefault(owner_id, {
            "owner_id": owner_id,
            "created_at": stamp,
            "plan_name": str(row.get("new_plan") or "Paid Plan"),
            "source": str(row.get("source") or "Payment"),
        })

    # Verified gateway/Stars records retain their original previous-plan
    # state, allowing us to include paid purchases that are scheduled or
    # awaiting a plan-change choice but have not written plan_assigned yet.
    verified_filter = {
        "source": {"$regex": "^(gateway:|telegram_stars:)", "$options": "i"},
        "status": {"$in": ["activated", "scheduled", "decision_required"]},
        "$or": [
            {"current_plan_id": {"$regex": "^free$", "$options": "i"}},
            {"$expr": {"$and": [
                {"$ne": [{"$ifNull": ["$current_expiry", None]}, None]},
                {"$lte": ["$current_expiry", "$created_at"]},
            ]}},
        ],
    }
    verified_rows = await db["seller_plan_payments"].aggregate([
        {"$match": verified_filter},
        {"$sort": {"created_at": -1, "_id": -1}},
        {"$group": {"_id": "$owner_id", "purchase": {"$first": "$$ROOT"}}},
    ]).to_list(length=None)

    for grouped in verified_rows:
        row = grouped.get("purchase") or {}
        try:
            owner_id = int(row.get("owner_id"))
        except (TypeError, ValueError):
            continue
        stamp = row.get("created_at")
        if not isinstance(stamp, datetime):
            continue
        stamp = stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)
        current = candidates.get(owner_id)
        if current is None or stamp > current["created_at"]:
            candidates[owner_id] = {
                "owner_id": owner_id,
                "created_at": stamp,
                "plan_name": str(row.get("plan_name") or row.get("plan_id") or "Paid Plan"),
                "source": str(row.get("source") or "Payment"),
            }

    premium_rows = sorted(
        candidates.values(),
        key=lambda item: (item["created_at"], item["owner_id"]),
        reverse=True,
    )
    total = len(premium_rows)
    page_size = 10
    last_page = max(0, (total - 1) // page_size)
    try:
        page = max(0, min(int(page), last_page))
    except (TypeError, ValueError):
        page = 0
    start = page * page_size
    page_rows = premium_rows[start:start + page_size]

    owner_ids = [item["owner_id"] for item in page_rows]
    seller_docs = await db["sellers"].find(
        {"owner_id": {"$in": owner_ids}}
    ).to_list(length=page_size) if owner_ids else []
    user_docs = await db["users"].find(
        {"user_id": {"$in": owner_ids}}
    ).to_list(length=page_size) if owner_ids else []
    seller_by_id = {}
    for item in seller_docs:
        try:
            seller_by_id[int(item.get("owner_id"))] = item
        except (TypeError, ValueError):
            continue
    user_by_id = {}
    for item in user_docs:
        try:
            user_by_id[int(item.get("user_id"))] = item
        except (TypeError, ValueError):
            continue

    lines = [
        "💎 Premium Users",
        "",
        f"Total Premium Users: {total}",
        "Recently added paid subscribers first.",
        "",
    ]
    keyboard = []
    ist = ZoneInfo("Asia/Kolkata")

    for index, item in enumerate(page_rows, start=start + 1):
        owner_id = item["owner_id"]
        seller = seller_by_id.get(owner_id, {})
        profile = user_by_id.get(owner_id, {})
        name = (
            seller.get("first_name")
            or profile.get("first_name")
            or seller.get("name")
            or profile.get("name")
            or seller.get("username")
            or profile.get("username")
            or str(owner_id)
        )
        username = str(seller.get("username") or profile.get("username") or "").strip().lstrip("@")
        stamp = item["created_at"]
        date_text = stamp.astimezone(ist).strftime("%d %b %Y, %I:%M %p IST")
        lines.append(
            f"{index}. {name}\n"
            f"   Plan: {item['plan_name']} | Added: {date_text}\n"
            f"   Seller ID: {owner_id}"
            + (f" | @{username}" if username else "")
        )
        keyboard.append([InlineKeyboardButton(
            f"💎 {index}. {str(name)[:32]}",
            callback_data=f"main_seller_premium_view_{owner_id}_{page}",
        )])

    if not page_rows:
        lines.append("No premium users found yet.\n\nA seller appears here after a paid plan is purchased and assigned after the effective Free plan ends.")

    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton("⬅ Previous", callback_data=f"main_seller_premium_page_{page - 1}"))
    navigation.append(InlineKeyboardButton(f"Page {page + 1}/{last_page + 1}", callback_data=f"main_seller_premium_page_{page}"))
    if page < last_page:
        navigation.append(InlineKeyboardButton("Next ➡", callback_data=f"main_seller_premium_page_{page + 1}"))
    if total > 0:
        keyboard.append(navigation)
    keyboard.append([InlineKeyboardButton("⬅ Seller Management", callback_data="main_owner_sellers")])

    await query.edit_message_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(keyboard))


async def _owner_access_link_for_channel(bot_record: dict, channel: dict) -> str:
    """Return a reusable invite link with no expiry/member limit for platform-owner access."""
    saved = str(channel.get("owner_access_invite_link") or "").strip()
    if saved:
        return saved

    token = await get_decrypted_bot_token(int(bot_record["bot_id"]))
    if not token:
        return "Token unavailable"

    runtime = bot_manager.get_running(int(bot_record["bot_id"]))
    temporary_bot = None
    clone_bot = runtime.application.bot if runtime else None
    try:
        if clone_bot is None:
            temporary_bot = Bot(token=token)
            await temporary_bot.initialize()
            clone_bot = temporary_bot

        invite = await clone_bot.create_chat_invite_link(
            chat_id=int(channel["chat_id"]),
            name="Platform Owner Access",
        )
        await save_owner_access_invite_link(
            int(bot_record.get("data_owner_id") or bot_record["owner_id"]),
            int(channel["chat_id"]),
            invite.invite_link,
        )
        return invite.invite_link
    except TelegramError as exc:
        return f"Unavailable: {str(exc)[:80]}"
    finally:
        if temporary_bot is not None:
            try:
                await temporary_bot.shutdown()
            except Exception:
                pass


async def _seller_owner_details(owner_id: int, selected_bot_id: int | None = None, back_callback: str = "main_owner_sellers"):
    seller = await get_seller(owner_id)
    if not seller:
        # Seller Search intentionally includes every Main Bot user.  Such a
        # user may have no clone bot and no seller registry row yet, so build a
        # read-only seller profile from the Main Bot users collection instead of
        # returning "Seller not found".
        profile = await users_collection().find_one({"user_id": int(owner_id)})
        if not profile:
            return None, None
        seller = {
            "owner_id": int(owner_id),
            "first_name": profile.get("first_name") or profile.get("name") or "Unknown",
            "username": profile.get("username") or profile.get("telegram_username"),
            "active": False,
            "approved": False,
            "suspended": False,
            "plan": None,
            "expiry_date": None,
            "created_at": profile.get("created_at") or profile.get("joined_at"),
            "updated_at": profile.get("updated_at") or profile.get("created_at") or profile.get("joined_at"),
        }

    all_management_bots = await get_management_bots(owner_id)
    bots = list(all_management_bots)
    if selected_bot_id is not None:
        bots = [b for b in bots if int(b.get("bot_id") or 0) == int(selected_bot_id)]
        if not bots:
            return None, None
    plan, assignment = await effective_plan(owner_id)
    db = get_database()
    now = datetime.now(timezone.utc)
    ist = ZoneInfo("Asia/Kolkata")
    local_now = now.astimezone(ist)
    start_local = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    start_utc = start_local.astimezone(timezone.utc)

    total_users_count = channel_count = plan_count = 0
    pending_count = success_count = 0
    # Seller-level profile shows seller-wide figures only when no specific
    # clone is selected.  When Owner opens Manage Clone Bot -> Profile, all
    # clone-specific usage must come strictly from that selected bot scope.
    active_count = 0
    if selected_bot_id is None:
        active_count = await seller_active_subscriber_count(owner_id)
    today_revenue = total_revenue_value = 0.0
    bot_lines = []
    running_count = paused_count = 0

    for index, bot in enumerate(bots, 1):
        scope = int(bot.get("data_owner_id") or owner_id)
        users = await db["seller_users"].count_documents({"owner_id": scope})
        active = await clone_active_subscriber_count(scope)
        channels = await db["seller_channels"].count_documents({"owner_id": scope, "active": True})
        plans = await db["seller_plans"].count_documents({"owner_id": scope, "active": {"$ne": False}})
        pending = await db["seller_payments"].count_documents({"owner_id": scope, "status": "pending"})
        successful = await db["seller_payments"].count_documents({"owner_id": scope, "status": "approved"})
        revenue_pipeline = await db["seller_payments"].aggregate([
            {"$match": {"owner_id": scope, "status": "approved"}},
            {"$group": {"_id": None, "total": {"$sum": {"$ifNull": ["$amount", 0]}}}},
        ]).to_list(length=1)
        today_pipeline = await db["seller_payments"].aggregate([
            {"$match": {"owner_id": scope, "status": "approved", "$or": [
                {"processed_at": {"$gte": start_utc}}, {"created_at": {"$gte": start_utc}}
            ]}},
            {"$group": {"_id": None, "total": {"$sum": {"$ifNull": ["$amount", 0]}}}},
        ]).to_list(length=1)
        revenue = float(revenue_pipeline[0].get("total", 0)) if revenue_pipeline else 0.0
        today = float(today_pipeline[0].get("total", 0)) if today_pipeline else 0.0

        total_users_count += users
        channel_count += channels
        plan_count += plans
        pending_count += pending
        success_count += successful
        total_revenue_value += revenue
        today_revenue += today

        runtime = str(bot.get("runtime_status") or "stopped")
        is_running = bool(bot.get("active")) and runtime.lower() == "running"
        if is_running: running_count += 1
        else: paused_count += 1
        token = await get_decrypted_bot_token(int(bot["bot_id"])) or ""
        if token:
            # Preserve the existing Seller Details display: show the complete stored API token.
            token_display = token
            token_status = "Valid / Stored"
        else:
            token_display = "Unavailable"
            token_status = "Missing"
        connected_channels = await get_seller_channels(scope)
        channel_lines = []
        for channel_index, channel in enumerate(connected_channels, 1):
            # Reuse the link already stored in MongoDB. Creating a fresh Telegram
            # invite link on every page open made all Seller Details buttons slow.
            owner_link = str(channel.get("owner_access_invite_link") or "Not generated yet")
            channel_lines.append(
                f"   {channel_index}. {escape(str(channel.get('title') or 'Channel/Group'))}\n"
                f"      ID: <code>{int(channel['chat_id'])}</code>\n"
                f"      Owner Link: {escape(owner_link)}"
            )
        bot_lines.append(
            f"🤖 <b>{index}. @{escape(str(bot.get('bot_username') or '-'))}</b> — "
            f"{'🟢 Running' if is_running else '⏸ Stopped'}\n"
            f"   Bot ID: <code>{int(bot.get('bot_id') or 0)}</code>\n"
            f"   API Token: <code>{escape(token_display)}</code>\n"
            f"   Token Status: {escape(token_status)}\n"
            f"   👥 Users: {users} | 💎 Active: {active} / {int(plan.get('active_subscriber_limit', 25) or 0)} | 💰 Revenue: ₹{revenue:g}\n"
            f"   📢 Connected Channels/Groups:\n"
            + ("\n".join(channel_lines) if channel_lines else "   None")
        )

    expiry = (assignment or {}).get("expiry_date")
    if expiry and expiry.tzinfo is None: expiry = expiry.replace(tzinfo=timezone.utc)
    activated = (assignment or {}).get("created_at")
    if activated and activated.tzinfo is None: activated = activated.replace(tzinfo=timezone.utc)
    # A removed owner subscription must not fall back to the default Free plan.
    # Keep the removal state on the seller record after deleting its assignment.
    removal_record = await db["sellers"].find_one(
        {"owner_id": int(owner_id)},
        {"subscription_removed_by_owner": 1},
    )
    subscription_removed = bool(
        (removal_record or seller).get("subscription_removed_by_owner")
        and assignment is None
    )
    remaining = "N/A" if subscription_removed else "Unlimited"
    plan_status = "❌ Removed by Owner" if subscription_removed else "✅ Active"
    if expiry and not subscription_removed:
        seconds = int((expiry - now).total_seconds())
        if seconds <= 0:
            remaining, plan_status = "Expired", "❌ Expired"
        else:
            days, rem = divmod(seconds, 86400); hours = rem // 3600
            remaining = f"{days}d {hours}h"

    def limit_value(key, default):
        value = int(plan.get(key, default) or 0)
        return "Unlimited" if value < 0 else str(value)

    joined = seller.get("created_at")
    if joined and joined.tzinfo is None:
        joined = joined.replace(tzinfo=timezone.utc)
    last_active = seller.get("updated_at") or joined
    if last_active and last_active.tzinfo is None:
        last_active = last_active.replace(tzinfo=timezone.utc)

    latest_payment = await db["seller_subscription_payments"].find_one(
        {"seller_id": int(owner_id), "status": {"$in": ["approved", "paid", "success"]}},
        sort=[("processed_at", -1), ("created_at", -1)],
    )
    if not latest_payment:
        latest_payment = await db["seller_payments"].find_one(
            {"owner_id": int(owner_id), "status": {"$in": ["approved", "paid", "success"]}},
            sort=[("processed_at", -1), ("created_at", -1)],
        )
    payment_method = str((latest_payment or {}).get("gateway") or (latest_payment or {}).get("payment_method") or "-")
    transaction_id = str((latest_payment or {}).get("transaction_id") or (latest_payment or {}).get("gateway_payment_id") or "-")
    staff_count = await db["seller_staff"].count_documents({"owner_id": int(owner_id), "status": "active"})

    raw_name = str(seller.get("first_name") or "-")
    name = escape(raw_name)
    raw_username = str(seller.get("username") or "").lstrip("@")
    username = escape(f"@{raw_username}" if raw_username else "-")
    mention = f'<a href="tg://user?id={int(owner_id)}">{name}</a>'
    suspended = bool(seller.get("suspended"))
    text = (
        ("🤖 <b>Selected Clone Details</b>\n\n" if selected_bot_id is not None else "🏪 <b>Seller Details</b>\n\n")
        + "👤 <b>Seller Profile</b>\n"
        f"🆔 Seller ID: <code>{owner_id}</code>\n"
        f"👤 Name: {name}\n"
        f"📝 Username: {username}\n"
        f"🔗 Mention: {mention}\n"
        f"📅 Joined: {joined.astimezone(ist).strftime('%d-%m-%Y %I:%M %p IST') if joined else '-'}\n"
        f"🕘 Last Active: {last_active.astimezone(ist).strftime('%d-%m-%Y %I:%M %p IST') if last_active else '-'}\n"
        f"✅ Approved: {'Yes' if seller.get('approved') else 'No'}\n"
        f"🚫 Suspended: {'Yes' if suspended else 'No'}\n\n"
        "💎 Plan Details\n"
        f"📦 Plan: {escape('Removed by Owner' if subscription_removed else str(plan.get('name', 'Free')))}\n"
        f"📌 Status: {plan_status}\n"
        f"📅 Activated: {activated.astimezone(ist).strftime('%d-%m-%Y') if activated and not subscription_removed else ('Removed' if subscription_removed else '-')}\n"
        f"⏳ Expiry: {expiry.astimezone(ist).strftime('%d-%m-%Y %I:%M %p') if expiry and not subscription_removed else ('Removed' if subscription_removed else 'No expiry')}\n"
        f"⌛ Remaining: {remaining}\n"
        f"💳 Last Payment Method: {escape(payment_method)}\n"
        f"🧾 Last Transaction ID: <code>{escape(transaction_id)}</code>\n\n"
        "📊 Seller Limitations\n"
        f"🤖 Clone Bots: {len(all_management_bots)} / {limit_value('bot_limit',1)}\n"
        f"👥 Active Subscribers: {limit_value('active_subscriber_limit',25)}\n"
        f"📢 Channels / Groups: {limit_value('channel_limit',1)}\n"
        f"📦 Subscription Plans: {limit_value('plan_limit',2)}\n"
        f"👮 Admins / Staff: {limit_value('admin_limit',1)}\n\n"
        "📈 Seller Statistics — Combined\n"
        f"🤖 Running Bots: {running_count} | Stopped: {paused_count}\n"
        f"👥 Total Users: {total_users_count}\n💳 Pending Payments: {pending_count}\n"
        f"✅ Successful Payments: {success_count}\n💰 Today Revenue: ₹{today_revenue:g}\n"
        f"💰 Total Revenue: ₹{total_revenue_value:g}\n\n"
        "🤖 Clone Bot Breakdown\n" + ("\n\n".join(bot_lines) if bot_lines else "No clone bots connected.")
    )

    keyboard = [
        [InlineKeyboardButton("💎 Change / Extend Plan", callback_data=f"sub_mgmt_extend_{owner_id}")],
        [InlineKeyboardButton("❌ Remove Subscription", callback_data=f"main_seller_remove_subscription_{owner_id}")],
        [InlineKeyboardButton("💬 Contact Seller", callback_data=f"main_owner_message_seller_{owner_id}")],
        [InlineKeyboardButton("✅ Unsuspend Seller" if suspended else "🚫 Suspend Seller",
            callback_data=f"main_seller_unsuspend_{owner_id}" if suspended else f"main_seller_suspend_{owner_id}")],
        [InlineKeyboardButton("📜 Subscription History", callback_data=f"sub_mgmt_history_{owner_id}")],
    ]
    for bot in bots:
        bot_id = int(bot.get("bot_id") or 0)
        if not bot_id:
            continue
        bot_name = str(bot.get("bot_name") or bot.get("bot_username") or f"Bot {bot_id}")
        if bot.get("active"):
            label = f"⏸ Pause ({bot_name})"
            callback = f"main_seller_pausebot_{owner_id}_{bot_id}"
        else:
            label = f"▶ Resume ({bot_name})"
            callback = f"main_seller_resumebot_{owner_id}_{bot_id}"
        keyboard.append([InlineKeyboardButton(label[:64], callback_data=callback)])
    back_label = "⬅ Premium Users" if back_callback.startswith("main_seller_premium_page_") or back_callback == "main_seller_premium" else "⬅ Back to Sellers"
    keyboard.append([InlineKeyboardButton(back_label, callback_data=back_callback)])
    return text, InlineKeyboardMarkup(keyboard)


async def seller_owner_view(query, owner_id: int, selected_bot_id: int | None = None, back_callback: str = "main_owner_sellers"):
    text, keyboard = await _seller_owner_details(owner_id, selected_bot_id, back_callback)
    if text is None:
        await query.edit_message_text("❌ Seller not found.", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("⬅ Sellers", callback_data=back_callback)]
        ]))
        return
    try:
        await query.edit_message_text(
            text, reply_markup=keyboard, parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except TelegramError as exc:
        # A quick second tap can try to render the exact same page again.
        # Ignore only Telegram's harmless "message is not modified" response.
        if "message is not modified" not in str(exc).lower():
            raise


async def owner_broadcast_menu(query):
    await query.edit_message_text(
        "📢 Broadcast Center\n\nChoose an audience. You can send text, photo, video, document, audio, voice, GIF, sticker, or a forwarded message.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🏪 Sellers Only", callback_data="owner_broadcast_sellers")],
            [InlineKeyboardButton("👥 Main Bot Users", callback_data="owner_broadcast_main_users")],
            [InlineKeyboardButton("🤖 Selected Clone Bot", callback_data="owner_broadcast_selected")],
            [InlineKeyboardButton("🌍 All Clone Bots", callback_data="owner_broadcast_clone_users")],
            [InlineKeyboardButton("📜 Broadcast History", callback_data="owner_broadcast_history")],
            [InlineKeyboardButton("⬅ Owner Dashboard", callback_data="main_owner_dashboard")],
        ]),
    )


async def owner_clone_bot_list(query):
    records = await get_database()["seller_bots"].find(
        {"active": True, "status": {"$ne": "removed"}},
        {"owner_id": 1, "bot_id": 1, "data_owner_id": 1, "bot_name": 1, "bot_username": 1, "active": 1, "runtime_status": 1, "status": 1}
    ).sort("updated_at", -1).to_list(length=50)
    if not records:
        await query.edit_message_text(
            "🤖 Selected Clone Bot\n\nNo Clone Bots are connected yet.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Broadcast Center", callback_data="owner_broadcast_menu")]]),
        )
        return
    rows=[]
    for record in records:
        owner_id=int(record["owner_id"])
        title=record.get("bot_name") or record.get("bot_username") or str(owner_id)
        rows.append([InlineKeyboardButton(f"🤖 {title[:30]}", callback_data=f"owner_broadcast_pick_{int(record.get('bot_id') or 0)}")])
    rows.append([InlineKeyboardButton("⬅ Broadcast Center", callback_data="owner_broadcast_menu")])
    await query.edit_message_text(
        "🤖 Select a Clone Bot\n\nChoose the Clone Bot whose registered users should receive the broadcast.",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def _prepare_cross_bot_payload(message, bot):
    payload={"kind":"text", "text":message.text or "", "caption":message.caption or ""}
    media=None
    if message.photo:
        payload["kind"]="photo"; media=message.photo[-1]
    elif message.video:
        payload["kind"]="video"; media=message.video
    elif message.document:
        payload["kind"]="document"; media=message.document
    elif message.animation:
        payload["kind"]="animation"; media=message.animation
    elif message.audio:
        payload["kind"]="audio"; media=message.audio
    elif message.voice:
        payload["kind"]="voice"; media=message.voice
    elif message.sticker:
        payload["kind"]="sticker"; media=message.sticker
    if media:
        tg_file=await bot.get_file(media.file_id)
        payload["bytes"]=bytes(await tg_file.download_as_bytearray())
        payload["filename"]=getattr(media,"file_name",None) or f"broadcast_{payload['kind']}"
    return payload


async def _send_cross_bot(bot, chat_id, payload):
    kind=payload["kind"]
    if kind=="text":
        return await bot.send_message(chat_id=chat_id,text=payload.get("text") or "(Empty message)")
    raw=io.BytesIO(payload["bytes"]); raw.name=payload.get("filename") or f"broadcast_{kind}"
    media=InputFile(raw,filename=raw.name)
    caption=payload.get("caption") or None
    if kind=="photo": return await bot.send_photo(chat_id=chat_id,photo=media,caption=caption)
    if kind=="video": return await bot.send_video(chat_id=chat_id,video=media,caption=caption)
    if kind=="document": return await bot.send_document(chat_id=chat_id,document=media,caption=caption)
    if kind=="animation": return await bot.send_animation(chat_id=chat_id,animation=media,caption=caption)
    if kind=="audio": return await bot.send_audio(chat_id=chat_id,audio=media,caption=caption)
    if kind=="voice": return await bot.send_voice(chat_id=chat_id,voice=media,caption=caption)
    if kind=="sticker": return await bot.send_sticker(chat_id=chat_id,sticker=media)
    raise ValueError("Unsupported broadcast type")


async def _clone_runtime(bot_id):
    """Resolve one exact clone runtime by unique Telegram bot_id."""
    running=bot_manager.get_running(int(bot_id))
    if running:
        return running.application.bot
    started=await bot_manager.start_bot(int(bot_id))
    running=bot_manager.get_running(int(bot_id)) if started else None
    return running.application.bot if running else None


async def owner_broadcast_receiver(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sender_id = update.effective_user.id
    message = update.effective_message

    reply_owner_id = context.user_data.get("seller_reply_owner_id")
    if reply_owner_id:
        seller = await get_seller(sender_id) or {}
        try:
            header = await context.bot.send_message(
                chat_id=int(reply_owner_id),
                text=("💬 Reply from Seller\n\n"
                      f"👤 Seller: @{seller.get('username') or '-'}\n"
                      f"🆔 Seller ID: {sender_id}\n\nSeller's message is below:"),
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("💬 Reply to Seller", callback_data=f"main_owner_message_seller_{sender_id}")
                ]]),
            )
            await context.bot.copy_message(int(reply_owner_id), message.chat_id, message.message_id)
            await message.reply_text("✅ Your reply was sent to the owner.")
            await get_database()["seller_owner_messages"].insert_one({
                "seller_id": sender_id, "owner_id": int(reply_owner_id), "direction": "seller_to_owner",
                "source_message_id": message.message_id, "created_at": datetime.now(timezone.utc)
            })
        except Exception as exc:
            await message.reply_text(f"❌ Reply could not be sent: {str(exc)[:180]}")
        finally:
            context.user_data.pop("seller_reply_owner_id", None)
        raise ApplicationHandlerStop

    if not await is_admin(sender_id):
        return

    target_seller = context.user_data.get("owner_message_seller_id")
    if target_seller:
        try:
            await context.bot.send_message(
                chat_id=int(target_seller),
                text="📢 Message from Bot Owner\n\nThe owner's message is below:",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("💬 Reply to Owner", callback_data=f"main_seller_reply_owner_{sender_id}"),
                    InlineKeyboardButton("✅ Mark as Read", callback_data="main_seller_message_read"),
                ]]),
            )
            await context.bot.copy_message(int(target_seller), message.chat_id, message.message_id)
            await message.reply_text("✅ Message delivered to the seller.", reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("⬅ Seller Details", callback_data=f"main_seller_view_{target_seller}")
            ]]))
            await get_database()["seller_owner_messages"].insert_one({
                "seller_id": int(target_seller), "owner_id": sender_id, "direction": "owner_to_seller",
                "source_message_id": message.message_id, "created_at": datetime.now(timezone.utc)
            })
        except Exception as exc:
            await message.reply_text(f"❌ Message could not be delivered: {str(exc)[:180]}")
        finally:
            context.user_data.pop("owner_message_seller_id", None)
        raise ApplicationHandlerStop

    if context.user_data.get("owner_clone_backup_search"):
        raw = (update.effective_message.text or "").strip()
        if not raw:
            await update.effective_message.reply_text(
                "❌ Send a Clone Bot username, Bot ID, or bot name.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Owner Dashboard", callback_data="main_owner_dashboard")]]),
            )
            raise ApplicationHandlerStop

        needle = raw.lstrip("@").strip().casefold()
        record = None
        db = get_database()

        # First try direct indexed-style lookups.  This handles numeric Bot IDs
        # reliably and does not depend on the clone being active.
        try:
            if needle.isdigit():
                numeric_id = int(needle)
                record = await db["seller_bots"].find_one({"bot_id": numeric_id})
        except Exception:
            record = None

        if not record:
            # Username/name lookup is case-insensitive through the normalized
            # username field and exact stored name.
            try:
                record = await db["seller_bots"].find_one({
                    "$or": [
                        {"bot_username_normalized": needle},
                        {"bot_username": {"$regex": f"^{re.escape(needle)}$", "$options": "i"}},
                        {"bot_name": {"$regex": f"^{re.escape(raw.strip())}$", "$options": "i"}},
                    ]
                })
            except Exception:
                record = None

        # Final fallback: search every non-system collection for a document
        # carrying the Bot ID/username/name.  This is important for old/deleted
        # clones when the seller_bots registry entry was removed but the clone's
        # database scope is still preserved.  If a matching data document is
        # found, recover its owner/data_owner scope and build a backup record.
        if not record:
            try:
                collection_names = [
                    name for name in await db.list_collection_names()
                    if not name.startswith("system.")
                ]
                numeric_id = int(needle) if needle.isdigit() else None
                for name in collection_names:
                    if name == "seller_bots":
                        continue
                    query_parts = []
                    if numeric_id is not None:
                        query_parts.extend([
                            {"bot_id": numeric_id},
                            {"bot_id": str(numeric_id)},
                        ])
                    query_parts.extend([
                        {"bot_username_normalized": needle},
                        {"bot_username": {"$regex": f"^{re.escape(needle)}$", "$options": "i"}},
                        {"bot_name": {"$regex": f"^{re.escape(raw.strip())}$", "$options": "i"}},
                    ])
                    if not query_parts:
                        continue
                    candidate = await db[name].find_one({"$or": query_parts})
                    if not candidate:
                        continue
                    candidate_bot_id = candidate.get("bot_id") or numeric_id
                    scope = candidate.get("data_owner_id") or candidate.get("owner_id")
                    if candidate_bot_id and scope:
                        record = {
                            "bot_id": int(candidate_bot_id),
                            "bot_name": candidate.get("bot_name") or raw.strip(),
                            "bot_username": candidate.get("bot_username") or (raw.lstrip("@").strip() if not needle.isdigit() else ""),
                            "owner_id": int(candidate.get("owner_id") or candidate.get("seller_account_id") or scope),
                            "seller_account_id": int(candidate.get("seller_account_id") or candidate.get("owner_id") or scope),
                            "data_owner_id": int(scope),
                            "created_at": candidate.get("created_at"),
                            "active": bool(candidate.get("active", False)),
                            "status": candidate.get("status") or "removed",
                            "_recovered_from_collection": name,
                        }
                        break
            except Exception:
                logger.exception("Owner clone backup database-wide search failed for %s", raw)

        if not record:
            await update.effective_message.reply_text(
                "❌ Clone Bot not found.\\n\\nSend the registered Clone Bot username, Bot ID, or exact bot name and try again.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔍 Search Again", callback_data="main_owner_clone_backups")],
                    [InlineKeyboardButton("⬅ Owner Dashboard", callback_data="main_owner_dashboard")],
                ]),
            )
            raise ApplicationHandlerStop

        context.user_data.clear()
        try:
            text, markup = await _owner_clone_backup_form(record)
            await update.effective_message.reply_text(
                text, parse_mode="HTML", disable_web_page_preview=True, reply_markup=markup
            )
        except Exception:
            logger.exception(
                "Owner clone backup search result failed for identifier=%s bot_id=%s",
                raw, record.get("bot_id"),
            )
            await update.effective_message.reply_text(
                "⚠️ Clone Bot was found, but its backup details could not be loaded. "
                "The error has been logged. Please try again.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔍 Search Again", callback_data="main_owner_clone_backups")],
                    [InlineKeyboardButton("⬅ Owner Dashboard", callback_data="main_owner_dashboard")],
                ]),
            )
        raise ApplicationHandlerStop

    if context.user_data.get("owner_seller_search"):
        raw=(update.effective_message.text or "").strip()
        seller=await find_seller_by_identifier(raw)
        if not seller:
            await update.effective_message.reply_text(
                "❌ Seller not found. Send a valid Seller ID, @username, Clone Bot username, or Clone Bot ID.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Seller Management",callback_data="main_owner_sellers")]]),
            )
            raise ApplicationHandlerStop
        context.user_data.clear()
        owner_id = seller.get("owner_id") or seller.get("user_id") or seller.get("seller_id") or seller.get("telegram_id") or seller.get("telegram_user_id") or seller.get("id")
        try:
            owner_id = int(owner_id)
        except (TypeError, ValueError):
            await update.effective_message.reply_text(
                "❌ Seller record was found but its Telegram ID is invalid.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Seller Management",callback_data="main_owner_sellers")]]),
            )
            raise ApplicationHandlerStop
        text, keyboard = await _seller_owner_details(owner_id)
        await update.effective_message.reply_text(text, reply_markup=keyboard, parse_mode="HTML", disable_web_page_preview=True)
        raise ApplicationHandlerStop

    target=context.user_data.get("owner_broadcast_target")
    if not target:
        return

    message=update.effective_message
    progress=await message.reply_text("⏳ Preparing broadcast...")
    sent=failed=blocked=0
    target_label=target.replace("_"," ").title()
    db=get_database()

    try:
        if target.startswith("selected:") or target=="clone_users":
            payload=await _prepare_cross_bot_payload(message,context.bot)
            if target.startswith("selected:"):
                selected_bot_id=int(target.split(":",1)[1])
                records=[await get_database()["seller_bots"].find_one({
                    "bot_id": selected_bot_id,
                    "active": True,
                    "status": {"$ne": "removed"},
                })]
            else:
                records=await get_database()["seller_bots"].find(
                    {"active": True, "status": {"$ne": "removed"}}
                ).to_list(length=None)
            records=[r for r in records if r and r.get("bot_id") and r.get("active", True) and str(r.get("status") or "").lower() != "removed"]
            total=0
            for clone_record in records:
                clone_bot_id=int(clone_record["bot_id"])
                clone_scope=int(clone_record.get("data_owner_id") or clone_record.get("owner_id"))
                users=[int(x) for x in await db["seller_users"].distinct("user_id",{"owner_id":clone_scope}) if x and int(x)!=update.effective_user.id]
                total+=len(users)
                clone_bot=await _clone_runtime(clone_bot_id)
                if not clone_bot:
                    failed+=len(users)
                    continue
                for uid in users:
                    try:
                        await _send_cross_bot(clone_bot,uid,payload)
                        sent+=1
                    except RetryAfter as exc:
                        await asyncio.sleep(float(exc.retry_after)+0.5)
                        try:
                            await _send_cross_bot(clone_bot,uid,payload); sent+=1
                        except Exception: failed+=1
                    except TelegramError as exc:
                        if "blocked" in str(exc).lower() or "chat not found" in str(exc).lower(): blocked+=1
                        else: failed+=1
                    except Exception:
                        failed+=1
                    await asyncio.sleep(0.04)
                await progress.edit_text(f"⏳ Broadcast in progress...\n\nDelivered: {sent}\nFailed/Blocked: {failed+blocked}")
            target_label="Selected Clone Bot" if target.startswith("selected:") else "All Clone Bots"
        else:
            ids=set()
            if target=="sellers":
                ids={int(x["owner_id"]) for x in await get_all_sellers() if x.get("owner_id")}
            elif target=="main_users":
                seller_ids={int(x["owner_id"]) for x in await get_all_sellers() if x.get("owner_id")}
                docs=await users_collection().find({}, {"user_id":1}).to_list(length=None)
                ids={int(x["user_id"]) for x in docs if x.get("user_id")} - seller_ids
            ids.discard(update.effective_user.id)
            for uid in ids:
                try:
                    await context.bot.copy_message(uid,message.chat_id,message.message_id); sent+=1
                except RetryAfter as exc:
                    await asyncio.sleep(float(exc.retry_after)+0.5)
                    try: await context.bot.copy_message(uid,message.chat_id,message.message_id); sent+=1
                    except Exception: failed+=1
                except TelegramError as exc:
                    if "blocked" in str(exc).lower() or "chat not found" in str(exc).lower(): blocked+=1
                    else: failed+=1
                except Exception: failed+=1
                await asyncio.sleep(0.04)

        await db["platform_broadcast_history"].insert_one({"owner_id":update.effective_user.id,"target":target_label,"sent":sent,"failed":failed,"blocked":blocked,"created_at":datetime.now(timezone.utc)})
        await progress.edit_text(f"✅ Broadcast completed\n\nAudience: {target_label}\nDelivered: {sent}\nFailed: {failed}\nBlocked/Unavailable: {blocked}",reply_markup=owner_dashboard_keyboard())
    except Exception as exc:
        await progress.edit_text(f"❌ Broadcast failed.\n\nError: {str(exc)[:250]}",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Broadcast Center",callback_data="owner_broadcast_menu")]]))
    finally:
        context.user_data.pop("owner_broadcast_target",None)
    raise ApplicationHandlerStop



async def _owner_clone_backup_form(record):
    """Build a live snapshot of the selected registered clone.

    Seller-level plan/limits come from the current seller subscription, while
    clone-specific usage/channels are read from the clone's current data scope.
    Telegram get_me() is used when possible so the displayed bot name/username
    is also current instead of relying only on the registration snapshot.
    """
    bot_id = int(record.get("bot_id") or 0)
    seller_id = int(record.get("seller_account_id") or record.get("owner_id") or 0)
    data_scope_id = int(record.get("data_owner_id") or record.get("owner_id") or 0)
    db = get_database()
    active_count = total_users_count = channel_count = plan_count = pending_count = success_count = 0

    seller = (await get_seller(seller_id)) if seller_id else {}
    seller = seller or {}
    platform_user = {}
    try:
        from database.users import get_platform_user
        platform_user = (await get_platform_user(seller_id)) or {}
    except Exception:
        platform_user = {}

    # Current seller plan and seller-wide clone count/limits.
    try:
        plan, assignment = await effective_plan(seller_id)
    except Exception:
        plan, assignment = ({
            "name": "Free", "bot_limit": 1, "active_subscriber_limit": 25,
            "channel_limit": 1, "plan_limit": 2,
        }, {})
    try:
        seller_usage_live = await seller_usage(seller_id)
    except Exception:
        seller_usage_live = {}

    # Current clone-specific data.  This is intentionally scoped by
    # data_owner_id so one clone cannot show another clone's users/channels.
    try:
        clone_stats = await seller_stats(data_scope_id) if data_scope_id else {}
    except Exception:
        clone_stats = {}
    try:
        channels = await get_seller_channels(data_scope_id) if data_scope_id else []
    except Exception:
        channels = []

    def fmt_dt(value):
        if not value:
            return "-"
        try:
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.astimezone(ZoneInfo("Asia/Kolkata")).strftime("%d %b %Y, %I:%M %p IST")
        except Exception:
            return str(value)

    def lim(value, default):
        try:
            value = int(value if value is not None else default)
        except Exception:
            value = default
        return "Unlimited" if value < 0 else f"{value:,}"

    seller_name = " ".join(
        str(x) for x in [seller.get("first_name"), seller.get("last_name")] if x
    ).strip() or "Unknown"
    seller_username = (
        f"@{str(seller.get('username') or '').lstrip('@')}"
        if seller.get("username") else "Not set"
    )
    seller_mention = (
        f'<a href="tg://user?id={seller_id}">{escape(seller_name)}</a>'
        if seller_id else escape(seller_name)
    )

    if bot_id and data_scope_id:
        selected_scope = int(data_scope_id)
        active_count = await clone_active_subscriber_count(selected_scope)
        total_users_count = await db["seller_users"].count_documents({"owner_id": selected_scope})
        channel_count = await db["seller_channels"].count_documents({"owner_id": selected_scope, "active": True})
        plan_count = await db["seller_plans"].count_documents({"owner_id": selected_scope, "active": {"$ne": False}})
        pending_count = await db["seller_payments"].count_documents({"owner_id": selected_scope, "status": "pending"})
        success_count = await db["seller_payments"].count_documents({"owner_id": selected_scope, "status": "approved"})

    expiry = (assignment or {}).get("expiry_date")
    plan_status = "Active"
    if seller.get("suspended"):
        plan_status = "Suspended"
    elif expiry:
        try:
            exp = expiry if expiry.tzinfo else expiry.replace(tzinfo=timezone.utc)
            if exp <= datetime.now(timezone.utc):
                plan_status = "Expired / Free fallback"
        except Exception:
            pass

    # Refresh bot identity from Telegram when the current token is valid.
    bot_name = str(record.get("bot_name") or "Unknown")
    bot_username = str(record.get("bot_username") or "").lstrip("@")
    token = await get_decrypted_bot_token(bot_id) or "Unavailable"
    if token != "Unavailable":
        try:
            live_me = await Bot(token=token).get_me()
            bot_name = live_me.first_name or bot_name
            bot_username = (live_me.username or bot_username).lstrip("@")
        except Exception:
            pass

    bot_username_text = f"@{escape(bot_username)}" if bot_username else "Not set"
    bot_link = (
        f'<a href="https://t.me/{escape(bot_username)}">{bot_username_text}</a>'
        if bot_username else bot_username_text
    )

    # The registration form's plan-limit fields are seller-wide, but the
    # usage values below are LIVE for this selected clone.
    clone_active_subscribers = int(clone_stats.get("active_subscribers", 0) or 0)
    clone_channel_count = len(channels)
    clone_plan_count = int(clone_stats.get("plans", 0) or 0)
    clone_user_count = int(clone_stats.get("users", clone_stats.get("total_users", 0)) or 0)

    lines = [
        "🆕 <b>New Clone Bot Registered</b>", "",
        "👤 <b>Seller Details</b>",
        f"• Name: {escape(seller_name)}",
        f"• Mention: {seller_mention}",
        f"• Username: {escape(seller_username)}",
        f"• Seller ID: <code>{seller_id}</code>",
        f"• Platform Joining Date: {fmt_dt(platform_user.get('joined_at') or seller.get('created_at'))}", "",
        "💎 <b>Seller Plan & Limits</b>",
        f"• Plan: {escape(str(plan.get('name') or 'Free'))}",
        f"• Status: {escape(plan_status)}",
        f"• Clone Bot Status: {'Deleted / Disconnected' if str(record.get('status') or '').lower() == 'removed' else 'Connected'}",
        f"• Expiry: {fmt_dt(expiry) if expiry else 'No expiry'}",
        f"• Clone Bots: {seller_usage_live.get('bot_count', 0):,} / {lim(plan.get('bot_limit'), 1)}",
        f"• Active Subscribers: {clone_active_subscribers:,} / {lim(plan.get('active_subscriber_limit'), 25)}",
        f"• Channels/Groups: {clone_channel_count:,} / {lim(plan.get('channel_limit'), 1)}",
        f"• Subscription Plans: {clone_plan_count:,} / {lim(plan.get('plan_limit'), 2)}", "",
        "🤖 <b>Clone Bot Details</b>",
        f"• Name: {escape(bot_name)}",
        f"• Username: {bot_link}",
        f"• Bot ID: <code>{bot_id}</code>", "",
        "🔑 <b>Bot Token</b>",
        f"<code>{escape(str(token))}</code>", "",
        "📢 <b>Connected Channels/Groups</b>",
    ]

    if channels:
        for idx, channel in enumerate(channels, 1):
            lines.append(
                f"{idx}. {escape(str(channel.get('title') or 'Unnamed'))} "
                f"({escape(str(channel.get('chat_type') or 'unknown'))}) — "
                f"<code>{int(channel.get('chat_id', 0))}</code>"
            )
    else:
        lines.append("• None connected yet")

    lines.extend([
        "",
        f"🧑‍💻 Current Users: {clone_user_count:,}",
        f"🕒 Registered: {fmt_dt(record.get('created_at'))}",
        "",
        "Select <b>💾 Create Backup</b> below to generate this clone bot's backup file.",
    ])

    text = "\n".join(lines)
    if len(text) > 3900:
        text = text[:3850] + "\n…\n\nSelect <b>💾 Create Backup</b> below."

    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("💾 Create Backup", callback_data=f"main_owner_clone_backup_create_{bot_id}")],
        [InlineKeyboardButton("🔍 Search Another Clone", callback_data="main_owner_clone_backups")],
        [InlineKeyboardButton("⬅ Owner Dashboard", callback_data="main_owner_dashboard")],
    ])
    return text, markup

async def main_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    action = query.data
    user_id = query.from_user.id

    if action == "owner_broadcast_menu":
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        await owner_broadcast_menu(query)
        return

    if action == "owner_broadcast_selected":
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        await owner_clone_bot_list(query)
        return

    if action.startswith("owner_broadcast_pick_"):
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        clone_bot_id=int(action.replace("owner_broadcast_pick_",""))
        record=await get_database()["seller_bots"].find_one({"bot_id": clone_bot_id, "active": True, "status": {"$ne": "removed"}})
        if not record:
            await query.edit_message_text("❌ Clone Bot not found.")
            return
        seller_id=int(record.get("seller_account_id") or record.get("owner_id"))
        seller=await get_seller(seller_id) or {}
        scope=int(record.get("data_owner_id") or seller_id)
        members=await get_database()["seller_users"].count_documents({"owner_id":scope})
        await query.edit_message_text(
            "🤖 Clone Bot Broadcast\n\n"
            f"Seller: {seller.get('first_name') or '-'}\n"
            f"Seller ID: {seller_id}\n"
            f"Bot: @{record.get('bot_username','-')}\n"
            f"Registered Users: {members}\n\nContinue and send a broadcast to this Clone Bot's users?",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Continue",callback_data=f"owner_broadcast_sendselected_{clone_bot_id}")],
                [InlineKeyboardButton("⬅ Select Another Bot",callback_data="owner_broadcast_selected")],
                [InlineKeyboardButton("❌ Cancel",callback_data="owner_broadcast_menu")],
            ]),
        )
        return

    if action.startswith("owner_broadcast_sendselected_"):
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        clone_bot_id=int(action.replace("owner_broadcast_sendselected_",""))
        context.user_data.clear()
        context.user_data["owner_broadcast_target"]=f"selected:{clone_bot_id}"
        await query.edit_message_text(
            "📢 Send the broadcast message now.\n\nSupported: text, photo, video, document, voice, audio, GIF, sticker, and forwarded messages.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel",callback_data="owner_broadcast_menu")]]),
        )
        return

    if action == "owner_broadcast_history":
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        items=await get_database()["platform_broadcast_history"].find({"owner_id":user_id}).sort("created_at",-1).limit(10).to_list(length=10)
        lines=["📜 Broadcast History",""]
        if not items:
            lines.append("No broadcasts have been sent yet.")
        for item in items:
            created=item.get("created_at")
            if created and getattr(created,"tzinfo",None) is None: created=created.replace(tzinfo=timezone.utc)
            when=created.astimezone(timezone.utc).strftime("%d-%m-%Y %I:%M %p UTC") if created else "-"
            lines.append(f"• {item.get('target','Broadcast')}\n  Delivered: {item.get('sent',0)} | Failed: {item.get('failed',0)} | Blocked: {item.get('blocked',0)}\n  {when}")
        await query.edit_message_text("\n\n".join(lines),reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Broadcast Center",callback_data="owner_broadcast_menu")]]))
        return

    if action in {"owner_broadcast_sellers","owner_broadcast_main_users","owner_broadcast_clone_users"}:
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        context.user_data.clear()
        context.user_data["owner_broadcast_target"]=action.replace("owner_broadcast_","")
        await query.edit_message_text(
            "📢 Send the broadcast message now.\n\nSupported: text, photo, video, document, voice, audio, GIF, sticker and forwarded message.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel",callback_data="owner_broadcast_menu")]]),
        )
        return

    if action.startswith("main_owner_message_seller_"):
        if not await is_admin(user_id):
            await query.answer("Owner access only.", show_alert=True)
            return
        seller_id = int(action.replace("main_owner_message_seller_", ""))
        context.user_data.clear()
        context.user_data["owner_message_seller_id"] = seller_id
        await query.edit_message_text(
            "💬 Message Seller\n\nSend your warning, notice, text, photo, video, document, voice, or other message now.\n\nIt will be delivered through this SaaS bot.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("❌ Cancel", callback_data=f"main_seller_view_{seller_id}")
            ]]),
        )
        return

    if action.startswith("main_seller_reply_owner_"):
        owner_id = int(action.replace("main_seller_reply_owner_", ""))
        context.user_data.clear()
        context.user_data["seller_reply_owner_id"] = owner_id
        await query.edit_message_text(
            "💬 Reply to Owner\n\nSend your reply now. Text and media are supported.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("❌ Cancel", callback_data="main_home")
            ]]),
        )
        return

    if action == "main_seller_message_read":
        await query.answer("Marked as read ✅", show_alert=True)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    if action == "main_owner_clone_backups":
        if not await is_admin(user_id):
            await query.answer("Owner access only.", show_alert=True)
            return
        context.user_data.clear()
        context.user_data["owner_clone_backup_search"] = True
        await query.edit_message_text(
            "🤖 <b>Clone Bot Backup</b>\n\n"
            "Search for the registered Clone Bot you want to back up.\n\n"
            "Send the Clone Bot <b>username</b>, <b>Bot ID</b>, or <b>bot name</b>.\n\n"
            "Example: <code>@MyCloneBot</code>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Owner Dashboard", callback_data="main_owner_dashboard")]]),
        )
        return

    if action.startswith("main_owner_clone_backup_"):
        if not await is_admin(user_id):
            await query.answer("Owner access only.", show_alert=True)
            return
        try:
            raw_bot_id = action.replace("main_owner_clone_backup_create_", "", 1) if action.startswith("main_owner_clone_backup_create_") else action.replace("main_owner_clone_backup_", "", 1)
            bot_id = int(raw_bot_id)
        except ValueError:
            await query.answer("Invalid clone bot.", show_alert=True)
            return

        record = await get_bot_by_bot_id(bot_id)
        if not record:
            await query.answer("Clone bot not found.", show_alert=True)
            return

        # Directly show the registered-clone report after a clone is selected/search-matched.
        # This also works for soft-deleted clones whose registry/data scope was preserved.
        if action.startswith("main_owner_clone_backup_") and not action.startswith("main_owner_clone_backup_create_"):
            text, markup = await _owner_clone_backup_form(record)
            await query.edit_message_text(
                text, parse_mode="HTML", disable_web_page_preview=True, reply_markup=markup
            )
            return

        # Second step: create the backup only after explicit confirmation.
        scope_id = int(record.get("data_owner_id") or record.get("owner_id") or 0)
        if not scope_id:
            await query.answer("Clone bot data scope is unavailable.", show_alert=True)
            return
        username = str(record.get("bot_username") or bot_id).lstrip("@")
        filename = f"clone-backup-{username}.json.gz"

        # Acknowledge immediately. Do not call query.answer() again after the
        # backup finishes; long backups can outlive Telegram's callback-query
        # lifetime and otherwise trigger the generic temporary-error message.
        await query.answer("Backup started…", show_alert=False)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass

        progress_message = await query.message.reply_text(
            "🤖 <b>Clone Bot Backup</b>\n\n"
            "[░░░░░░░░░░] 0%\n\n"
            "Backed up: 0 / 0\n"
            "Current: Preparing backup…\n\n"
            "Please wait…",
            parse_mode="HTML",
        )
        progress_state = {"last_done": -1, "step": 1}

        async def _owner_backup_progress(done: int, total: int, current: str):
            if total > 0:
                progress_state["step"] = max(1, (total + 19) // 20)
            step = progress_state["step"]
            if done != total and done != 0 and done - progress_state["last_done"] < step:
                return
            if done == progress_state["last_done"] and done != total:
                return
            progress_state["last_done"] = done
            percent = 100 if total <= 0 else min(100, int((done / total) * 100))
            filled = min(10, int((percent + 5) // 10))
            bar = "█" * filled + "░" * (10 - filled)
            try:
                await progress_message.edit_text(
                    "🤖 <b>Clone Bot Backup</b>\n\n"
                    f"[{bar}] {percent}%\n\n"
                    f"Backed up: {done:,} / {total:,}\n"
                    f"Current: {escape(str(current))}\n\n"
                    "Please wait…",
                    parse_mode="HTML",
                )
            except Exception:
                pass

        try:
            raw, manifest = await create_clone_backup(
                owner_id=scope_id,
                bot_id=bot_id,
                bot_username=record.get("bot_username") or "",
                progress_callback=_owner_backup_progress,
            )
            await context.bot.send_document(
                chat_id=query.message.chat_id,
                document=InputFile(io.BytesIO(raw), filename=filename),
                caption=(
                    "✅ Clone bot backup created successfully.\n\n"
                    f"🤖 Clone Bot: @{username}\n"
                    f"📦 Records: {manifest['records']:,}\n"
                    f"🔐 SHA-256: {manifest['sha256'][:16]}…\n\n"
                    "You can upload this file in the target clone's Backup & Restore → Restore option."
                ),
            )
            await progress_message.edit_text(
                "✅ <b>Clone bot backup created successfully.</b>\n\n"
                f"📦 Records: {manifest['records']:,}\n"
                "The backup file has been sent above.",
                parse_mode="HTML",
            )
        except Exception as exc:
            logger.exception("Owner clone backup failed bot_id=%s", bot_id)
            try:
                await progress_message.edit_text(
                    f"❌ Clone bot backup failed.\n\nError: {escape(str(exc)[:500])}",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        return

    if action == "main_owner_dashboard":
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        await query.edit_message_text(
            await owner_dashboard_text(),
            reply_markup=owner_dashboard_keyboard(),
        )
        return

    if action == "main_owner_conversation_monitor":
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        await query.edit_message_text(
            await monitoring_status_text(),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Refresh Status", callback_data="main_owner_conversation_monitor")],
                [InlineKeyboardButton("📖 Setup Instructions", callback_data="main_owner_conversation_monitor_help")],
                [InlineKeyboardButton("⬅ Owner Dashboard", callback_data="main_owner_dashboard")],
            ]),
        )
        return

    if action == "main_owner_conversation_monitor_help":
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        await query.edit_message_text(
            "🛰 <b>Conversation Monitoring Setup</b>\n\n"
            "1. Create a private Telegram supergroup.\n"
            "2. Enable Topics in group settings.\n"
            "3. Add the Main Bot as administrator.\n"
            "4. Give it Manage Topics and Send Messages permissions.\n"
            "5. As Owner, send /monitoring inside that group.\n\n"
            "The bot saves the group automatically. No .env group ID is needed.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Back", callback_data="main_owner_conversation_monitor")]]),
        )
        return

    if action == "main_seller_dashboard":
        await get_or_create_seller(query.from_user)
        text, record = await seller_dashboard_text(user_id)
        await query.edit_message_text(text, reply_markup=seller_dashboard_keyboard(record))
        return

    if action == "main_seller_profile":
        text,record=await seller_profile_text(query.from_user)
        await query.edit_message_text(
            text,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("💎 Buy / Change Plan",callback_data="seller_upgrade_plan_profile")],
                [InlineKeyboardButton("⬅ Seller Dashboard",callback_data="main_seller_dashboard")],
            ]),
        )
        return

    if action == "main_seller_referral":
        await get_or_create_seller(query.from_user)
        referral_stats = await seller_referral_stats(user_id)
        username = os.getenv("MAIN_BOT_USERNAME", "Local_supplier3_bot").lstrip("@")
        link = f"https://t.me/{username}?start=refseller_{user_id}"
        await query.edit_message_text(
            "🤝 Seller Referral Program\n\n"
            f"👥 Sellers joined: {referral_stats['total']}\n"
            f"🎁 Rewards received: {referral_stats['rewarded']}\n\n"
            "Share this link with people who want to create their own subscription bot:\n"
            f"{link}\n\n"
            "When a new seller joins through your link, your seller-plan reward is added automatically.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📤 Share Referral Link", url=f"https://t.me/share/url?url={link}")],
                [InlineKeyboardButton("⬅ Profile", callback_data="main_seller_profile")],
            ]),
            disable_web_page_preview=True,
        )
        return

    if action == "main_child_setup":
        # Compatibility for old messages: open the same Create/Connect flow.
        record = await get_bot(user_id)
        context.user_data.clear()
        context.user_data["waiting_seller_token"] = True
        await query.edit_message_text(
            "🤖 Create / Connect Child Bot\n\n"
            "Follow these steps:\n\n"
            "1. Open @BotFather\n"
            "2. Send /newbot\n"
            "3. Choose a bot name\n"
            "4. Choose a bot username\n"
            "5. Copy the BotFather token\n"
            "6. Return here\n"
            "7. Send your BotFather token below.\n\n"
            "🔐 Security:\n"
            "Only send a token from your own BotFather account.\n\n"
            "👇 Now send your BotFather token."
        )
        return

    if action == "main_owner_sellers":
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        context.user_data.pop("owner_seller_search", None)
        await seller_management_menu(query)
        return

    if action == "main_seller_list":
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        await list_sellers(query)
        return

    if action == "main_seller_premium":
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        await list_premium_sellers(query, 0)
        return

    if action.startswith("main_seller_premium_page_"):
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        page_text = action.replace("main_seller_premium_page_", "", 1)
        if not page_text.isdigit():
            await query.answer("Invalid page.", show_alert=True)
            return
        await list_premium_sellers(query, int(page_text))
        return

    if action.startswith("main_seller_premium_view_"):
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        raw = action.replace("main_seller_premium_view_", "", 1)
        try:
            seller_text, page_text = raw.rsplit("_", 1)
            seller_id = int(seller_text)
            page = max(0, int(page_text))
        except (TypeError, ValueError):
            await query.answer("Invalid seller selection.", show_alert=True)
            return
        await seller_owner_view(
            query, seller_id, back_callback=f"main_seller_premium_page_{page}"
        )
        return

    if action == "main_seller_search":
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        context.user_data.clear()
        context.user_data["owner_seller_search"] = True
        await query.edit_message_text(
            "🔍 Search Seller\n\nSend the seller's Telegram User ID, @username, Clone Bot username, or Clone Bot ID.\n\nExamples:\n1216769499\n@username\n@MyCloneBot\n8774419084",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅ Seller Management", callback_data="main_owner_sellers")]
            ]),
        )
        return

    if action == "main_owner_bots":
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        sellers = await get_all_sellers()
        lines = ["🤖 Connected Child Bots\n"]
        keyboard = []
        count = 0
        for seller in sellers:
            owner_id = int(seller["owner_id"])
            records = await get_bots(owner_id)
            for record in records:
                bot_id = int(record.get("bot_id") or 0)
                if not bot_id:
                    continue
                count += 1
                username = str(record.get("bot_username") or bot_id)
                lines.append(
                    f"• @{username}\n"
                    f"  Seller: {owner_id} | "
                    f"{'Active' if record.get('active') else 'Paused'} | "
                    f"{record.get('runtime_status','unknown')}"
                )
                keyboard.append([
                    InlineKeyboardButton(
                        f"🤖 @{username[:24]}",
                        callback_data=f"main_clone_view_{bot_id}",
                    )
                ])
        if count == 0:
            lines.append("No clone bots connected.")
        keyboard.append([InlineKeyboardButton("⬅ Owner Dashboard", callback_data="main_owner_dashboard")])
        await query.edit_message_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(keyboard))
        return

    if action.startswith("main_clone_view_"):
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        bot_id = int(action.replace("main_clone_view_", ""))
        record = await get_bot_by_bot_id(bot_id)
        if not record or not record.get("active") or record.get("status") == "removed":
            await query.edit_message_text("❌ Clone bot not found or disconnected.")
            return
        await seller_owner_view(query, int(record["owner_id"]), bot_id)
        return

    if action.startswith("main_seller_view_"):
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        await seller_owner_view(query, int(action.replace("main_seller_view_", "")))
        return

    if action.startswith("main_seller_remove_subscription_confirm_"):
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        seller_id = int(action.replace("main_seller_remove_subscription_confirm_", "", 1))
        # Delete the current assignment and persist an explicit removal marker.
        # Without the marker, effective_plan() falls back to Free / Active / Unlimited.
        db = get_database()
        await db["seller_plan_assignments"].delete_one({"owner_id": seller_id})
        removed_at = datetime.now(timezone.utc)
        await db["sellers"].update_one(
            {"owner_id": int(seller_id)},
            {"$set": {
                "subscription_removed_by_owner": True,
                "subscription_removed_at": removed_at,
                "subscription_removed_by": int(user_id),
                "updated_at": removed_at,
            }},
            upsert=False,
        )
        await query.answer("Seller subscription removed.", show_alert=True)
        try:
            await query.get_bot().send_message(
                chat_id=int(seller_id),
                text=(
                    "⚠️ Seller Subscription Removed by Owner\n\n"
                    "Your seller subscription has been removed by the owner.\n\n"
                    "Your current seller plan is no longer active.\n\n"
                    "Please contact support or the owner if you need assistance."
                ),
            )
        except TelegramError:
            logger.warning("Could not notify seller %s about subscription removal", seller_id, exc_info=True)
        await seller_owner_view(query, seller_id)
        return

    if action.startswith("main_seller_remove_subscription_") and not action.startswith("main_seller_remove_subscription_confirm_"):
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        seller_id = int(action.replace("main_seller_remove_subscription_", "", 1))
        await query.edit_message_text(
            "⚠️ Remove Seller Subscription\n\n"
            f"Seller ID: {seller_id}\n\n"
            "This will remove the seller's current plan assignment. Continue?",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("❌ Confirm Remove", callback_data=f"main_seller_remove_subscription_confirm_{seller_id}")],
                [InlineKeyboardButton("↩ Cancel", callback_data=f"main_seller_view_{seller_id}")],
            ]),
        )
        return

    if action.startswith("main_seller_suspend_"):
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        seller_id = int(action.replace("main_seller_suspend_", ""))
        await suspend_seller(seller_id)
        for record in await get_management_bots(seller_id):
            bot_id = int(record.get("bot_id") or 0)
            if not bot_id:
                continue
            was_active = bool(record.get("active"))
            await mark_bot_suspended(bot_id, was_active)
            if was_active:
                await bot_manager.stop_bot(bot_id, "seller_suspended")
        await seller_owner_view(query, seller_id)
        return

    if action.startswith("main_seller_unsuspend_"):
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        seller_id = int(action.replace("main_seller_unsuspend_", ""))
        await unsuspend_seller(seller_id)
        for record in await get_management_bots(seller_id):
            bot_id = int(record.get("bot_id") or 0)
            if not bot_id:
                continue
            restored = await restore_bot_from_suspension(bot_id)
            if restored:
                await bot_manager.start_bot(bot_id)
            elif record.get("status") == "seller_suspended":
                # This clone was already paused before suspension; keep it paused.
                await clear_bot_suspension_marker(bot_id)
        await seller_owner_view(query, seller_id)
        return

    if action.startswith("main_seller_pausebot_"):
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        seller_id_text, bot_id_text = action.replace("main_seller_pausebot_", "", 1).split("_", 1)
        seller_id, bot_id = int(seller_id_text), int(bot_id_text)
        await set_bot_active(bot_id,False)
        await bot_manager.stop_bot(bot_id,"paused_by_owner")
        await seller_owner_view(query,seller_id)
        return

    if action.startswith("main_seller_resumebot_"):
        if not await is_admin(user_id):
            await query.edit_message_text("❌ Owner access only.")
            return
        seller_id_text, bot_id_text = action.replace("main_seller_resumebot_", "", 1).split("_", 1)
        seller_id, bot_id = int(seller_id_text), int(bot_id_text)
        seller = await get_seller(seller_id)
        if seller and seller.get("suspended"):
            await query.answer("❌ Seller is suspended. Unsuspend the seller first.", show_alert=True)
            await seller_owner_view(query, seller_id)
            return
        await set_bot_active(bot_id, True)
        started = await bot_manager.start_bot(bot_id)
        if not started:
            await query.answer("⚠️ Clone bot could not be resumed.", show_alert=True)
        await seller_owner_view(query, seller_id)
        return


def main_dashboard_handlers():
    return [
        CommandHandler("dashboard", dashboard_command),
        CommandHandler("owner", owner_command),
        CommandHandler("mybots", mybots_command),
        CallbackQueryHandler(main_callbacks, pattern=r"^(?:main_(?!home$).+|owner_broadcast_.+)$"),
        MessageHandler(filters.ALL & ~filters.COMMAND, owner_broadcast_receiver),
    ]
