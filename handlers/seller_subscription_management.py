import logging
import re
from datetime import datetime, timezone
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, ContextTypes, MessageHandler, filters

from config import ADMIN_IDS
from database.admins import is_admin
from database.sellers import get_seller, sellers_collection
from database.platform_features import reserve_payment_fingerprint, release_payment_fingerprint, audit
from handlers.official_links import build_official_links_keyboard
from utils.branding import default_branding_text, append_branding
from utils.manual_payment import compose_manual_payment_text
logger = logging.getLogger(__name__)

# Owner editor preview is a separate message above the persistent editor controls.
_OWNER_MANUAL_PREVIEW_IDS = {}

from database.payment_gateways import get_gateway_config, set_gateway_preferences

from database.seller_subscriptions import (
    assign_plan_with_history, extend_plan_with_history, create_plan_request, create_seller_payment,
    current_plan_text, decide_seller_payment, delete_paid_plan, get_config,
    get_paid_plan, get_seller_payment, pending_seller_payments, save_paid_plan,
    seller_revenue_summary, set_subscription_suspension, subscription_history,
    update_config, usage_warning, validate_plan_limits,
)


def kb(rows): return InlineKeyboardMarkup(rows)
def back(target="sub_mgmt_home"): return kb([[InlineKeyboardButton("⬅ Back", callback_data=target)]])

def main_menu():
    return kb([
        [InlineKeyboardButton("💳 Payment Setting", callback_data="sub_mgmt_payment")],
        [InlineKeyboardButton("💎 Plan Manage", callback_data="sub_mgmt_paid"), InlineKeyboardButton("🆓 Free Plan Manage", callback_data="sub_mgmt_free")],
        [InlineKeyboardButton("🎁 Free Trial", callback_data="sub_mgmt_trial"), InlineKeyboardButton("🧾 Pending Payments", callback_data="sub_mgmt_pending")],
        [InlineKeyboardButton("👤 Assign / Suspend Seller", callback_data="sub_mgmt_seller_control")],
        [InlineKeyboardButton("📜 Subscription History", callback_data="sub_mgmt_history"), InlineKeyboardButton("💰 Seller Revenue", callback_data="sub_mgmt_revenue")],
        [InlineKeyboardButton("🏷 Branding Control", callback_data="sub_mgmt_branding")],
        [InlineKeyboardButton("⬅ Owner Dashboard", callback_data="main_owner_dashboard")],
    ])


async def extension_confirmation(update_message, context, seller_id, plan_id, days):
    seller=await get_seller(int(seller_id)) or {}
    plan=await get_paid_plan(plan_id) or {}
    from database.seller_subscriptions import get_assignment
    from datetime import timedelta
    current=await get_assignment(int(seller_id)) or {}
    current_expiry=current.get("expiry_date")
    if current_expiry and current_expiry.tzinfo is None:
        current_expiry=current_expiry.replace(tzinfo=timezone.utc)
    base=current_expiry if current_expiry and current_expiry>datetime.now(timezone.utc) else datetime.now(timezone.utc)
    new_expiry=base+timedelta(days=int(days))
    context.user_data.clear()
    context.user_data["pending_extension"]={"seller_id":int(seller_id),"plan_id":plan_id,"days":int(days)}
    await update_message.reply_text(
        "✅ Confirm Subscription Extension\n\n"
        f"Seller: {seller.get('first_name') or seller_id}\n"
        f"Plan: {plan.get('name',plan_id)}\n"
        f"Extension: +{int(days)} Days\n"
        f"New Expiry: {new_expiry.strftime('%d %b %Y')}\n\n"
        "Do you want to continue?",
        reply_markup=kb([
            [InlineKeyboardButton("✅ Confirm Extension",callback_data="sub_mgmt_extend_confirm")],
            [InlineKeyboardButton("❌ Cancel",callback_data=f"sub_mgmt_extend_cancel_{int(seller_id)}")],
        ]),
    )

async def _show_owner_payment_settings(q, cfg):
    gateway_cfg = await get_gateway_config("owner", 0, decrypt=True)
    gateways = gateway_cfg.get("gateways") or {}
    rz = gateways.get("razorpay") or {}
    cf = gateways.get("cashfree") or {}
    manual_enabled = bool(gateway_cfg.get("manual_enabled", True))
    stars_enabled = bool(gateway_cfg.get("stars_enabled", False))
    qr_added = bool(cfg.get("payment_qr_file_id"))
    text = (
        "💳 Payment Settings\n\n"
        f"{'✅' if rz.get('enabled') else '❌'} Razorpay: {'Enabled' if rz.get('enabled') else 'Disabled'} | Credentials: {'Added' if rz.get('key_id') and rz.get('key_secret') else 'Not added'}\n"
        f"{'✅' if cf.get('enabled') else '❌'} Cashfree: {'Enabled' if cf.get('enabled') else 'Disabled'} | Credentials: {'Added' if cf.get('client_id') and cf.get('client_secret') else 'Not added'}\n"
        f"{'✅' if manual_enabled else '❌'} Manual Payment: {'Enabled' if manual_enabled else 'Disabled'}\n"
        f"{'✅' if stars_enabled else '❌'} Telegram Stars: {'Enabled' if stars_enabled else 'Disabled'}\n\n"
        f"UPI ID: {cfg.get('payment_upi_id') or 'Not added'}\n"
        f"UPI Name: {cfg.get('payment_upi_name') or 'Not added'}\n"
        f"QR Code: {'Added ✅' if qr_added else 'Not added ❌'}"
    )
    markup = kb([
        [InlineKeyboardButton("🌐 Automatic Payment Gateway", callback_data="pgcfg_owner_home")],
        [InlineKeyboardButton("⭐ Telegram Stars", callback_data="sub_mgmt_stars_toggle")],
        [InlineKeyboardButton("💵 Manual Payment", callback_data="sub_mgmt_manual_payment")],
        [InlineKeyboardButton("⬅ Back", callback_data="sub_mgmt_home")],
    ])
    if q.message:
        bot = q.message.get_bot()
        try:
            await q.message.delete()
        except Exception:
            pass
        await bot.send_message(chat_id=int(q.message.chat_id), text=text, reply_markup=markup)


def _owner_manual_payment_keyboard(manual_enabled: bool, cfg: dict):
    has_qr = bool(cfg.get("payment_qr_file_id"))
    has_upi_id = bool(str(cfg.get("payment_upi_id") or "").strip())
    has_upi_name = bool(str(cfg.get("payment_upi_name") or "").strip())
    has_header = bool(str(cfg.get("payment_header") or "").strip())
    return kb([
        [InlineKeyboardButton(
            f"{'✅' if manual_enabled else '❌'} {'Disable' if manual_enabled else 'Enable'} Manual Payment",
            callback_data="sub_mgmt_manual_toggle",
        )],
        [InlineKeyboardButton(f"🖼 Upload QR / Video{' ✅' if has_qr else ''}", callback_data="sub_mgmt_payment_qr"),
         InlineKeyboardButton("🗑️", callback_data="sub_mgmt_payment_qr_remove")],
        [InlineKeyboardButton(f"🏦 Set UPI ID{' ✅' if has_upi_id else ''}", callback_data="sub_mgmt_payment_upi_id"),
         InlineKeyboardButton("🗑️", callback_data="sub_mgmt_payment_upi_id_remove")],
        [InlineKeyboardButton(f"👤 Set UPI Name{' ✅' if has_upi_name else ''}", callback_data="sub_mgmt_payment_upi_name"),
         InlineKeyboardButton("🗑️", callback_data="sub_mgmt_payment_upi_name_remove")],
        [InlineKeyboardButton(f"📝 Custom Header{' ✅' if has_header else ''}", callback_data="sub_mgmt_payment_header"),
         InlineKeyboardButton("🗑️", callback_data="sub_mgmt_payment_header_remove")],
        [InlineKeyboardButton("⬅ Back", callback_data="sub_mgmt_payment")],
    ])


async def _show_owner_manual_payment(q, cfg, *, delete_message_id=None):
    gateway_cfg = await get_gateway_config("owner", 0, decrypt=True)
    manual_enabled = bool(gateway_cfg.get("manual_enabled", True))
    preview_text = compose_manual_payment_text(
        header=cfg.get("payment_header") or "",
        title="💳 Manual Payment",
        plan="Selected Seller Plan",
        amount="Plan Price",
        upi_id=cfg.get("payment_upi_id") or "",
        upi_name=cfg.get("payment_upi_name") or "",
        footer="Sellers will see these details while buying a plan.",
    )
    markup = _owner_manual_payment_keyboard(manual_enabled, cfg)
    if not q.message:
        return
    bot = q.message.get_bot()
    chat_id = int(q.message.chat_id)
    old_preview_id = _OWNER_MANUAL_PREVIEW_IDS.pop(chat_id, None)
    if old_preview_id:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=int(old_preview_id))
        except Exception:
            pass
    target_message_id = delete_message_id or q.message.message_id
    if target_message_id:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=int(target_message_id))
        except Exception:
            pass

    media_id = str(cfg.get("payment_qr_file_id") or "")
    media_type = str(cfg.get("payment_qr_media_type") or "photo").lower()
    preview_message = None
    try:
        if media_id and media_type == "video":
            preview_message = await bot.send_video(chat_id=chat_id, video=media_id, caption=preview_text)
        elif media_id and media_type in {"image_document", "video_document"}:
            preview_message = await bot.send_document(chat_id=chat_id, document=media_id, caption=preview_text)
        elif media_id:
            preview_message = await bot.send_photo(chat_id=chat_id, photo=media_id, caption=preview_text)
    except Exception:
        logger.exception("Could not render owner manual-payment preview media")
    if preview_message is None:
        preview_message = await bot.send_message(chat_id=chat_id, text=preview_text)
    _OWNER_MANUAL_PREVIEW_IDS[chat_id] = int(preview_message.message_id)

    # Original editor heading and buttons remain in a distinct message below preview.
    return await bot.send_message(
        chat_id=chat_id,
        text="💵 Manual Payment",
        reply_markup=markup,
    )


async def _owner_manual_payment_prompt(q, context, state, prompt):
    bot = q.message.get_bot()
    chat_id = int(q.message.chat_id)
    try:
        await q.message.delete()
    except Exception:
        pass
    message = await bot.send_message(
        chat_id=chat_id,
        text=prompt,
        reply_markup=back("sub_mgmt_manual_payment"),
    )
    context.user_data.clear()
    context.user_data["sub_wait"] = state
    context.user_data["owner_manual_editor_prompt_id"] = int(message.message_id)
    context.user_data["owner_manual_editor_chat_id"] = int(message.chat_id)
    return message


async def _render_owner_editor_from_message(bot, chat_id: int, cfg: dict, delete_message_id=None):
    gateway_cfg = await get_gateway_config("owner", 0, decrypt=True)
    manual_enabled = bool(gateway_cfg.get("manual_enabled", True))
    preview_text = compose_manual_payment_text(
        header=cfg.get("payment_header") or "",
        title="💳 Manual Payment",
        plan="Selected Seller Plan",
        amount="Plan Price",
        upi_id=cfg.get("payment_upi_id") or "",
        upi_name=cfg.get("payment_upi_name") or "",
        footer="Sellers will see these details while buying a plan.",
    )
    markup = _owner_manual_payment_keyboard(manual_enabled, cfg)
    old_preview_id = _OWNER_MANUAL_PREVIEW_IDS.pop(int(chat_id), None)
    if old_preview_id:
        try:
            await bot.delete_message(chat_id=int(chat_id), message_id=int(old_preview_id))
        except Exception:
            pass
    if delete_message_id:
        try:
            await bot.delete_message(chat_id=int(chat_id), message_id=int(delete_message_id))
        except Exception:
            pass
    media_id = str(cfg.get("payment_qr_file_id") or "")
    media_type = str(cfg.get("payment_qr_media_type") or "photo").lower()
    preview_message = None
    try:
        if media_id and media_type == "video":
            preview_message = await bot.send_video(chat_id=int(chat_id), video=media_id, caption=preview_text)
        elif media_id and media_type in {"image_document", "video_document"}:
            preview_message = await bot.send_document(chat_id=int(chat_id), document=media_id, caption=preview_text)
        elif media_id:
            preview_message = await bot.send_photo(chat_id=int(chat_id), photo=media_id, caption=preview_text)
    except Exception:
        logger.exception("Could not render owner manual-payment preview media")
    if preview_message is None:
        preview_message = await bot.send_message(chat_id=int(chat_id), text=preview_text)
    _OWNER_MANUAL_PREVIEW_IDS[int(chat_id)] = int(preview_message.message_id)
    return await bot.send_message(
        chat_id=int(chat_id),
        text="💵 Manual Payment",
        reply_markup=markup,
    )


async def _show_paid_plan_manage(q, cfg):
    rows=[]
    lines=["💎 Plan Manage", ""]
    for plan in cfg.get("paid_plans", []):
        branding_on = bool(plan.get("branding_enabled", True))
        lines.append(
            f"• {plan.get('name','Plan')} — ₹{float(plan.get('price',0) or 0):g} / ⭐{int(plan.get('stars_price',0) or 0)} / {plan.get('duration_days',30)}d\n"
            f"  Bots: {plan.get('bot_limit', 1)} | Subscribers: {plan.get('active_subscriber_limit', 0)} | "
            f"Channels: {plan.get('channel_limit', 0)} | Plans: {plan.get('plan_limit', 0)} | Admins: {plan.get('admin_limit', 1)}\n"
            f"  Branding tag: {'ON' if branding_on else 'OFF'}"
        )
        rows.append([
            InlineKeyboardButton(f"✏ {plan.get('name','Plan')}", callback_data=f"sub_mgmt_paid_edit_{plan.get('plan_id')}"),
            InlineKeyboardButton(f"🏷 {'ON' if branding_on else 'OFF'}", callback_data=f"sub_mgmt_paid_branding_{plan.get('plan_id')}"),
            InlineKeyboardButton("🗑", callback_data=f"sub_mgmt_paid_del_{plan.get('plan_id')}"),
        ])
    rows += [[InlineKeyboardButton("➕ Add Custom Plan",callback_data="sub_mgmt_paid_add")],[InlineKeyboardButton("⬅ Back",callback_data="sub_mgmt_home")]]
    await q.edit_message_text("\n".join(lines), reply_markup=kb(rows))


async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; await q.answer(); a=q.data
    if not await is_admin(q.from_user.id): await q.answer("Owner only", show_alert=True); return
    cfg=await get_config()
    if a=="sub_mgmt_home":
        await q.edit_message_text("💼 Seller Subscription Management\n\nManage plans, payments, trial, seller status, history, revenue and branding.", reply_markup=main_menu()); return
    if a=="sub_mgmt_plans":
        await q.edit_message_text("📋 Plan Manage\n\nFree and paid plan limits are dynamic. Paid plans always keep SaaS branding.", reply_markup=back()); return
    if a=="sub_mgmt_payment":
        await _show_owner_payment_settings(q, cfg)
        return
    if a=="sub_mgmt_stars_toggle":
        gateway_cfg=await get_gateway_config("owner",0,decrypt=True)
        await set_gateway_preferences("owner",0,stars_enabled=not bool(gateway_cfg.get("stars_enabled",False)))
        cfg=await get_config()
        await _show_owner_payment_settings(q,cfg)
        return
    if a=="sub_mgmt_manual_payment":
        # Returning from a field/media prompt cancels its pending upload state.
        context.user_data.clear()
        await _show_owner_manual_payment(q, cfg)
        return
    if a=="sub_mgmt_manual_toggle":
        gateway_cfg=await get_gateway_config("owner",0,decrypt=True)
        await set_gateway_preferences("owner",0,manual_enabled=not gateway_cfg.get("manual_enabled",True))
        cfg=await get_config()
        await _show_owner_manual_payment(q, cfg)
        return
    if a in {"sub_mgmt_payment_upi_id", "sub_mgmt_payment_upi_name", "sub_mgmt_payment_header", "sub_mgmt_payment_qr"}:
        prompts = {
            "sub_mgmt_payment_upi_id": ("payment_upi_id", "🏦 Send Owner UPI ID."),
            "sub_mgmt_payment_upi_name": ("payment_upi_name", "👤 Send Owner UPI Name."),
            "sub_mgmt_payment_header": ("payment_header", "📝 Send the custom payment-page header (maximum 120 characters)."),
            "sub_mgmt_payment_qr": ("payment_qr", "🖼 Send a QR image or a video. Photo, image document, video or MP4 document are supported."),
        }
        state, prompt = prompts[a]
        await _owner_manual_payment_prompt(q, context, state, prompt)
        return
    if a in {"sub_mgmt_payment_qr_remove", "sub_mgmt_payment_upi_id_remove", "sub_mgmt_payment_upi_name_remove", "sub_mgmt_payment_header_remove"}:
        fields = {
            "sub_mgmt_payment_qr_remove": {"payment_qr_file_id": "", "payment_qr_media_type": ""},
            "sub_mgmt_payment_upi_id_remove": {"payment_upi_id": ""},
            "sub_mgmt_payment_upi_name_remove": {"payment_upi_name": ""},
            "sub_mgmt_payment_header_remove": {"payment_header": ""},
        }
        await update_config(**fields[a])
        cfg=await get_config()
        await _show_owner_manual_payment(q, cfg)
        return
    if a=="sub_mgmt_payment_preview":
        await _show_owner_manual_payment(q, cfg)
        return
    if a=="sub_mgmt_free":
        p=cfg.get("free_plan",{})
        text=("🆓 Free Plan Manage\n\n"+f"Bots: {p.get('bot_limit',1)}\nSubscribers: {p.get('active_subscriber_limit',25)}\nChannels: {p.get('channel_limit',1)}\nPlans: {p.get('plan_limit',2)}\nAdmins: {p.get('admin_limit',1)}\nBranding: Always ON")
        await q.edit_message_text(text, reply_markup=kb([[InlineKeyboardButton("✏ Edit Limits", callback_data="sub_mgmt_free_edit")],[InlineKeyboardButton("⬅ Back", callback_data="sub_mgmt_home")]])); return
    if a=="sub_mgmt_free_edit":
        context.user_data.clear(); context.user_data["sub_wait"]="free"
        await q.edit_message_text("Send: Bots | Subscribers | Channels | Plans | Admins", reply_markup=back("sub_mgmt_free")); return
    if a=="sub_mgmt_paid":
        await _show_paid_plan_manage(q, cfg)
        return
    if a.startswith("sub_mgmt_paid_branding_"):
        plan_id = a.replace("sub_mgmt_paid_branding_", "", 1)
        plans = list(cfg.get("paid_plans", []))
        changed = False
        for plan in plans:
            if str(plan.get("plan_id")) == plan_id:
                plan["branding_enabled"] = not bool(plan.get("branding_enabled", True))
                changed = True
                status = "ON" if plan["branding_enabled"] else "OFF"
                break
        if not changed:
            await q.answer("Plan not found.", show_alert=True)
            return
        await update_config(paid_plans=plans)
        cfg = await get_config(force_refresh=True)
        await _show_paid_plan_manage(q, cfg)
        return
    if a=="sub_mgmt_paid_add" or a.startswith("sub_mgmt_paid_edit_"):
        context.user_data.clear(); context.user_data["sub_wait"]="paid_add" if a.endswith("add") else "paid_edit"
        if a.startswith("sub_mgmt_paid_edit_"): context.user_data["sub_plan_id"]=a.replace("sub_mgmt_paid_edit_","")
        await q.edit_message_text("Send: Name | Price | Stars | Days | Bots | Subscribers | Channels | Plans | Admins",reply_markup=back("sub_mgmt_paid")); return
    if a.startswith("sub_mgmt_paid_del_"):
        await delete_paid_plan(a.replace("sub_mgmt_paid_del_","")); await q.edit_message_text("✅ Paid plan deleted.",reply_markup=back("sub_mgmt_paid")); return
    if a=="sub_mgmt_trial":
        await q.edit_message_text(f"🎁 Free Trial\n\nStatus: {'Enabled' if cfg.get('trial_enabled',True) else 'Disabled'}\nDays: {cfg.get('trial_days',7)}\nPlan: {cfg.get('trial_plan_id','starter')}", reply_markup=kb([[InlineKeyboardButton("🔄 Enable/Disable",callback_data="sub_mgmt_trial_toggle")],[InlineKeyboardButton("✏ Set Days & Plan",callback_data="sub_mgmt_trial_edit")],[InlineKeyboardButton("⬅ Back",callback_data="sub_mgmt_home")]])); return
    if a=="sub_mgmt_trial_toggle":
        await update_config(trial_enabled=not cfg.get("trial_enabled",True)); await q.edit_message_text("✅ Trial status updated.",reply_markup=back("sub_mgmt_trial")); return
    if a=="sub_mgmt_trial_edit":
        context.user_data.clear(); context.user_data["sub_wait"]="trial"
        await q.edit_message_text("Send: Days | Plan_ID",reply_markup=back("sub_mgmt_trial")); return
    if a=="sub_mgmt_pending":
        items=await pending_seller_payments(); rows=[]; lines=[f"🧾 Pending Seller Payments: {len(items)}\n"]
        for x in items[:30]:
            lines.append(f"• {x['payment_id']} | Seller {x['owner_id']} | {x['plan_name']} | ₹{x['amount']:g}")
            rows.append([InlineKeyboardButton(f"✅ {x['payment_id']}",callback_data=f"subpay_ok_{x['payment_id']}"),InlineKeyboardButton("❌",callback_data=f"subpay_no_{x['payment_id']}")])
        rows.append([InlineKeyboardButton("⬅ Back",callback_data="sub_mgmt_home")])
        await q.edit_message_text("\n".join(lines),reply_markup=kb(rows)); return
    if a.startswith("subpay_ok_") or a.startswith("subpay_no_"):
        pid=a.split("_",2)[2]; status="approved" if a.startswith("subpay_ok_") else "rejected"
        pay=await decide_seller_payment(pid,status,q.from_user.id)
        if not pay: await q.answer("Already processed",show_alert=True); return
        if status=="approved":
            assignment = await assign_plan_with_history(pay["owner_id"],pay["plan_id"],pay["duration_days"],"payment",pay["amount"],q.from_user.id)
            expiry = assignment.get("expiry_date")
            expiry_text = expiry.strftime("%d %b %Y, %I:%M %p UTC") if hasattr(expiry, "strftime") else "-"
            owner_notice = (
                "💳 Seller Plan Activated\n\n"
                f"Seller ID: {int(pay['owner_id'])}\n"
                f"Plan: {pay['plan_name']}\n"
                f"Duration: {int(pay['duration_days'])} Days\n"
                f"Payment: ₹{float(pay['amount']):g}\n"
                "Source: Manual Payment\n"
                f"Expiry: {expiry_text}"
            )
            for admin_id in {int(value) for value in ADMIN_IDS}:
                try:
                    await context.bot.send_message(admin_id, owner_notice)
                except Exception:
                    logger.exception(
                        "Seller paid-plan activation owner notice failed seller_id=%s admin_id=%s",
                        pay["owner_id"],
                        admin_id,
                    )
        try:
            await context.bot.send_message(
                pay["owner_id"],
                f"{'✅ Approved' if status=='approved' else '❌ Rejected'}\n\nPlan: {pay['plan_name']}\nAmount: ₹{pay['amount']:g}",
                reply_markup=(await build_official_links_keyboard()) if status=="approved" else None,
            )
        except Exception:
            pass
        await q.edit_message_text(f"✅ Payment {status}.",reply_markup=back("sub_mgmt_pending")); return
    if a=="sub_mgmt_seller_control":
        context.user_data.clear(); context.user_data["sub_wait"]="seller_lookup"
        await q.edit_message_text(
            "👤 Manage Seller Subscription\n\n"
            "Send the seller's Telegram User ID or @username.",
            reply_markup=back(),
        ); return
    if a.startswith("sub_mgmt_extend_") and a.replace("sub_mgmt_extend_", "").isdigit():
        seller_id=int(a.replace("sub_mgmt_extend_", ""))
        seller=await get_seller(seller_id)
        if not seller:
            await q.edit_message_text("❌ Seller not found.", reply_markup=back("main_owner_sellers")); return
        rows=[]
        for plan in cfg.get("paid_plans", []):
            if plan.get("active", True):
                rows.append([InlineKeyboardButton(
                    f"💎 {plan.get('name','Plan')}",
                    callback_data=f"sub_mgmt_extplan_{seller_id}_{plan['plan_id']}",
                )])
        rows.append([InlineKeyboardButton("⬅ Seller Details", callback_data=f"main_seller_view_{seller_id}")])
        await q.edit_message_text(
            f"⏳ Extend Subscription\n\nSeller: {seller.get('first_name') or seller_id}\n\nSelect a plan:",
            reply_markup=kb(rows),
        ); return
    if a.startswith("sub_mgmt_extplan_"):
        raw=a.replace("sub_mgmt_extplan_", "")
        seller_id_text, plan_id=raw.split("_", 1)
        seller_id=int(seller_id_text)
        plan=await get_paid_plan(plan_id)
        if not plan:
            await q.edit_message_text("❌ Plan not found.", reply_markup=back(f"sub_mgmt_extend_{seller_id}")); return
        rows=[
            [InlineKeyboardButton("7 Days",callback_data=f"sub_mgmt_extdays_{seller_id}_{plan_id}_7"),InlineKeyboardButton("15 Days",callback_data=f"sub_mgmt_extdays_{seller_id}_{plan_id}_15")],
            [InlineKeyboardButton("30 Days",callback_data=f"sub_mgmt_extdays_{seller_id}_{plan_id}_30"),InlineKeyboardButton("90 Days",callback_data=f"sub_mgmt_extdays_{seller_id}_{plan_id}_90")],
            [InlineKeyboardButton("180 Days",callback_data=f"sub_mgmt_extdays_{seller_id}_{plan_id}_180"),InlineKeyboardButton("365 Days",callback_data=f"sub_mgmt_extdays_{seller_id}_{plan_id}_365")],
            [InlineKeyboardButton("✍ Custom Days",callback_data=f"sub_mgmt_extcustom_{seller_id}_{plan_id}")],
            [InlineKeyboardButton("⬅ Select Plan",callback_data=f"sub_mgmt_extend_{seller_id}")],
        ]
        await q.edit_message_text(
            f"⏳ Extend Subscription\n\nSelected Plan: {plan.get('name',plan_id)}\n\nHow many days of validity do you want to add?",
            reply_markup=kb(rows),
        ); return
    if a.startswith("sub_mgmt_extdays_"):
        raw=a.replace("sub_mgmt_extdays_","")
        seller_id_text,rest=raw.split("_",1)
        plan_id,days_text=rest.rsplit("_",1)
        seller=await get_seller(int(seller_id_text)) or {}
        plan=await get_paid_plan(plan_id) or {}
        from database.seller_subscriptions import get_assignment
        from datetime import timedelta
        current=await get_assignment(int(seller_id_text)) or {}
        current_expiry=current.get("expiry_date")
        if current_expiry and current_expiry.tzinfo is None:
            current_expiry=current_expiry.replace(tzinfo=timezone.utc)
        base=current_expiry if current_expiry and current_expiry>datetime.now(timezone.utc) else datetime.now(timezone.utc)
        new_expiry=base+timedelta(days=int(days_text))
        context.user_data.clear()
        context.user_data["pending_extension"]={"seller_id":int(seller_id_text),"plan_id":plan_id,"days":int(days_text)}
        await q.edit_message_text(
            "✅ Confirm Subscription Extension\n\n"
            f"Seller: {seller.get('first_name') or seller_id_text}\n"
            f"Plan: {plan.get('name',plan_id)}\n"
            f"Extension: +{int(days_text)} Days\n"
            f"New Expiry: {new_expiry.strftime('%d %b %Y')}\n\n"
            "Do you want to continue?",
            reply_markup=kb([
                [InlineKeyboardButton("✅ Confirm Extension",callback_data="sub_mgmt_extend_confirm")],
                [InlineKeyboardButton("❌ Cancel",callback_data=f"sub_mgmt_extend_cancel_{int(seller_id_text)}")],
            ]),
        )
        return
    if a.startswith("sub_mgmt_extcustom_"):
        raw=a.replace("sub_mgmt_extcustom_","")
        seller_id_text,plan_id=raw.split("_",1)
        context.user_data.clear()
        context.user_data["sub_wait"]="extend_days"
        context.user_data["extend_seller_id"]=int(seller_id_text)
        context.user_data["extend_plan_id"]=plan_id
        await q.edit_message_text(
            "✍ Custom Validity\n\nSend only the number of days.\n\nExample: 30",
            reply_markup=back(f"sub_mgmt_extplan_{seller_id_text}_{plan_id}"),
        ); return
    if a=="sub_mgmt_extend_confirm":
        pending=context.user_data.get("pending_extension")
        if not pending:
            await q.edit_message_text(
                "❌ Extension session expired. Please select the seller again.",
                reply_markup=back("main_owner_sellers"),
            ); return
        result=await extend_plan_with_history(
            pending["seller_id"], pending["plan_id"], pending["days"],
            "owner", q.from_user.id,
        )
        expiry=result.get("expiry_date")
        seller=await get_seller(pending["seller_id"]) or {}
        plan=await get_paid_plan(pending["plan_id"]) or {}
        context.user_data.clear()
        try:
            await context.bot.send_message(
                pending["seller_id"],
                "✅ Your seller subscription has been extended.\n\n"
                f"Plan: {plan.get('name',pending['plan_id'])}\n"
                f"Added Validity: {pending['days']} days\n"
                f"New Expiry: {expiry.strftime('%d %b %Y, %I:%M %p UTC') if expiry else '-'}",
                reply_markup=await build_official_links_keyboard(),
            )
        except Exception:
            pass
        # Refresh the actual Seller Details page immediately after updating the
        # assignment, so Plan / Status / Expiry / Remaining are read from MongoDB
        # again instead of leaving the owner on a stale confirmation screen.
        try:
            await q.answer("Subscription extended successfully.", show_alert=False)
        except Exception:
            pass
        from handlers.main_dashboard import seller_owner_view
        await seller_owner_view(q, int(pending["seller_id"]))
        return
    if a.startswith("sub_mgmt_extend_cancel"):
        pending=context.user_data.get("pending_extension") or {}
        seller_id=pending.get("seller_id")
        if not seller_id and a.startswith("sub_mgmt_extend_cancel_"):
            seller_id=int(a.replace("sub_mgmt_extend_cancel_",""))
        context.user_data.clear()
        await q.edit_message_text(
            "❌ Extension cancelled.",
            reply_markup=back(f"main_seller_view_{seller_id}" if seller_id else "main_owner_sellers"),
        ); return
    if a == "sub_mgmt_history" or a.startswith("sub_mgmt_history_"):
        seller_id = None
        if a.startswith("sub_mgmt_history_"):
            raw_id = a.replace("sub_mgmt_history_", "", 1)
            if raw_id.isdigit():
                seller_id = int(raw_id)

        hist = await subscription_history(owner_id=seller_id, limit=25)
        seller = await get_seller(seller_id) if seller_id is not None else None
        if seller_id is not None:
            seller_name = (seller or {}).get("first_name") or str(seller_id)
            lines = [
                "📜 Seller Subscription History",
                "",
                f"Seller: {seller_name}",
                f"Seller ID: {seller_id}",
                "",
            ]
            back_target = f"main_seller_view_{seller_id}"
        else:
            lines = ["📜 Seller Subscription History", ""]
            back_target = "sub_mgmt_home"

        if not hist:
            lines.append("No subscription history found for this seller.")
        else:
            for h in hist:
                created = h.get("created_at")
                when = created.strftime("%d-%m-%Y %I:%M %p") if created else "-"
                plan_name = h.get("new_plan", h.get("target_plan_id", "-"))
                lines.append(
                    f"• {h.get('action', '-')}\n"
                    f"  Plan: {plan_name}\n"
                    f"  Date: {when}"
                )

        await q.edit_message_text(
            "\n\n".join(lines),
            reply_markup=back(back_target),
        )
        return
    if a=="sub_mgmt_revenue":
        r=await seller_revenue_summary(); await q.edit_message_text(f"💰 Seller Revenue\n\nTotal: ₹{r['total']:g} ({r['count']} payments)\nThis month: ₹{r['month_total']:g} ({r['month_count']} payments)",reply_markup=back()); return
    if a=="sub_mgmt_branding":
        enabled=bool(cfg.get("branding_enabled",True))
        current=str(cfg.get("branding_text") or "").strip() or default_branding_text()
        await q.edit_message_text(
            "🏷 Branding\n\n"
            f"Status: {'Enabled ✅' if enabled else 'Disabled ❌'}\n"
            f"Branding Text: {current}\n\n"
            "This branding appears below Clone Bot and Business Automation welcome messages.",
            reply_markup=kb([
                [InlineKeyboardButton("❌ Disable Branding" if enabled else "✅ Enable Branding",callback_data="sub_mgmt_branding_toggle")],
                [InlineKeyboardButton("✏ Edit Branding Text",callback_data="sub_mgmt_branding_edit")],
                [InlineKeyboardButton("👁 Preview",callback_data="sub_mgmt_branding_preview")],
                [InlineKeyboardButton("⬅ Owner Dashboard",callback_data="main_owner_dashboard")],
            ]),
        ); return
    if a=="sub_mgmt_branding_toggle":
        await update_config(branding_enabled=not bool(cfg.get("branding_enabled",True)))
        cfg=await get_config(force_refresh=True)
        enabled=bool(cfg.get("branding_enabled",True))
        current=str(cfg.get("branding_text") or "").strip() or default_branding_text()
        await q.edit_message_text(
            "🏷 Branding\n\n"
            f"Status: {'Enabled ✅' if enabled else 'Disabled ❌'}\n"
            f"Branding Text: {current}\n\n"
            "This branding appears below Clone Bot and Business Automation welcome messages.",
            reply_markup=kb([
                [InlineKeyboardButton("❌ Disable Branding" if enabled else "✅ Enable Branding",callback_data="sub_mgmt_branding_toggle")],
                [InlineKeyboardButton("✏ Edit Branding Text",callback_data="sub_mgmt_branding_edit")],
                [InlineKeyboardButton("👁 Preview",callback_data="sub_mgmt_branding_preview")],
                [InlineKeyboardButton("⬅ Owner Dashboard",callback_data="main_owner_dashboard")],
            ]),
        ); return
    if a=="sub_mgmt_branding_preview":
        preview=await append_branding("👋 Welcome to your subscription bot!")
        await q.message.reply_text(preview or "Branding is disabled.")
        return
    if a=="sub_mgmt_branding_edit":
        context.user_data.clear(); context.user_data["sub_wait"]="branding"
        await q.edit_message_text(
            "✏ Edit Branding Text\n\n"
            "Send the branding line.\n\n"
            "Example:\n🤖 Powered by @MainBotUsername",
            reply_markup=back("sub_mgmt_branding"),
        ); return

async def receive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    mode=context.user_data.get("sub_wait")
    if not mode or not await is_admin(update.effective_user.id): return
    text=(update.effective_message.text or "").strip()
    try:
        if mode == "payment_qr":
            await update.effective_message.reply_text("🖼 Please upload a QR image or video file.")
            return
        if mode=="payment_upi_id":
            if not text: raise ValueError("UPI ID required")
            await update_config(payment_upi_id=text)
        elif mode=="payment_upi_name":
            if not text: raise ValueError("UPI Name required")
            await update_config(payment_upi_name=text)
        elif mode=="payment_header":
            if not text: raise ValueError("Header cannot be blank. Use Remove from the editor to clear it.")
            if len(text) > 120: raise ValueError("Header must be 120 characters or less")
            await update_config(payment_header=text)
        elif mode=="free":
            raw=[x.strip() for x in text.split("|")]
            if len(raw)!=5: raise ValueError("Need 5 values")
            v=validate_plan_limits(*raw)
            cfg=await get_config(); p=dict(cfg.get("free_plan",{})); p.update(bot_limit=v[0],active_subscriber_limit=v[1],channel_limit=v[2],plan_limit=v[3],admin_limit=v[4],branding_enabled=True); await update_config(free_plan=p)
        elif mode in {"paid_add","paid_edit"}:
            x=[z.strip() for z in text.split("|")];
            if len(x)!=9: raise ValueError("Need 9 values")
            name,price,stars,days,bots,subs,channels,plans,admins=x; pid=context.user_data.get("sub_plan_id") or re.sub(r"[^a-z0-9]+","_",name.lower()).strip("_")
            name=name.strip()
            if not pid or not name: raise ValueError("Plan name must contain letters or numbers")
            if len(name) > 40: raise ValueError("Plan name must be 40 characters or less")
            parsed_price=float(price)
            parsed_stars=int(stars)
            if parsed_stars < 0 or parsed_stars > 2500: raise ValueError("Stars must be between 0 and 2500")
            if parsed_price < 0: raise ValueError("Price cannot be negative")
            duration=int(days)
            if duration < 1 or duration > 3650: raise ValueError("Duration must be between 1 and 3650 days")
            limits=validate_plan_limits(bots,subs,channels,plans,admins)
            await save_paid_plan({"plan_id":pid,"name":name,"price":parsed_price,"stars_price":parsed_stars,"duration_days":duration,"bot_limit":limits[0],"active_subscriber_limit":limits[1],"channel_limit":limits[2],"plan_limit":limits[3],"admin_limit":limits[4],"broadcast_enabled":True,"coupon_enabled":True,"referral_enabled":True,"analytics_enabled":True,"active":True})
        elif mode=="trial":
            days,pid=[x.strip() for x in text.split("|",1)]
            trial_days=int(days)
            if trial_days < 1 or trial_days > 365: raise ValueError("Trial days must be between 1 and 365")
            if not await get_paid_plan(pid): raise ValueError("Trial plan ID does not exist")
            await update_config(trial_days=trial_days,trial_plan_id=pid)
        elif mode=="branding":
            if not text: raise ValueError("Branding text required")
            if len(text) > 120: raise ValueError("Branding text must be 120 characters or less")
            await update_config(branding_text=text)
        elif mode=="seller_lookup":
            seller=None
            if text.startswith("@"):
                seller=await sellers_collection().find_one({"username": {"$regex": f"^{re.escape(text[1:])}$", "$options": "i"}})
            else:
                try:
                    seller=await get_seller(int(text))
                except ValueError:
                    seller=await sellers_collection().find_one({"username": {"$regex": f"^{re.escape(text)}$", "$options": "i"}})
            if not seller:
                raise ValueError("Seller not found")
            context.user_data.clear()
            await update.effective_message.reply_text(
                "👤 Seller Subscription\n\n"
                f"Seller: {seller.get('first_name') or '-'}\n"
                f"Username: @{seller.get('username') if seller.get('username') else 'Not set'}\n"
                f"Seller ID: {seller.get('owner_id')}\n\n"
                "Choose an action:",
                reply_markup=kb([
                    [InlineKeyboardButton("⏳ Extend Subscription", callback_data=f"sub_mgmt_extend_{seller['owner_id']}")],
                    [InlineKeyboardButton("⬅ Back", callback_data="sub_mgmt_home")],
                ]),
            )
            return
        elif mode=="extend_days":
            days=int(text)
            if days <= 0 or days > 3650:
                raise ValueError("Days must be between 1 and 3650")
            seller_id=int(context.user_data["extend_seller_id"])
            plan_id=context.user_data["extend_plan_id"]
            await extension_confirmation(update.effective_message,context,seller_id,plan_id,days)
            return
        if mode in {"payment_upi_id", "payment_upi_name", "payment_header"}:
            chat_id = int(context.user_data.get("owner_manual_editor_chat_id") or update.effective_message.chat_id)
            prompt_id = context.user_data.get("owner_manual_editor_prompt_id")
            context.user_data.clear()
            cfg = await get_config(force_refresh=True)
            await _render_owner_editor_from_message(context.bot, chat_id, cfg, prompt_id)
        else:
            context.user_data.clear()
            await update.effective_message.reply_text("✅ Saved.",reply_markup=main_menu())
    except Exception as e: await update.effective_message.reply_text(f"❌ Invalid format: {e}")

async def seller_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if context.user_data.get("sub_wait")=="payment_qr" and await is_admin(update.effective_user.id):
        file_id = ""
        media_type = ""
        if msg.photo:
            file_id = msg.photo[-1].file_id; media_type = "photo"
        elif msg.video:
            file_id = msg.video.file_id; media_type = "video"
        elif msg.document:
            mime = str(msg.document.mime_type or "").lower()
            if mime.startswith("image/"):
                file_id = msg.document.file_id; media_type = "image_document"
            elif mime.startswith("video/"):
                file_id = msg.document.file_id; media_type = "video_document"
        if not file_id:
            await msg.reply_text("❌ Send a QR image or video file (photo, image document, video or MP4 document).")
            return
        await update_config(payment_qr_file_id=file_id, payment_qr_media_type=media_type)
        chat_id = int(context.user_data.get("owner_manual_editor_chat_id") or msg.chat_id)
        prompt_id = context.user_data.get("owner_manual_editor_prompt_id")
        context.user_data.clear()
        cfg = await get_config(force_refresh=True)
        await _render_owner_editor_from_message(context.bot, chat_id, cfg, prompt_id)
        return

    # Seller payment proofs remain image-only; the video support above is editor-only.
    if not msg.photo:
        if context.user_data.get("seller_payment_plan"):
            await msg.reply_text("❌ Please upload a payment screenshot as an image.")
        return
    plan_id=context.user_data.get("seller_payment_plan")
    if not plan_id: return
    photo=update.effective_message.photo[-1]
    fingerprint=getattr(photo,"file_unique_id","")
    reserved = await reserve_payment_fingerprint(
        "seller",
        0,
        fingerprint,
        update.effective_user.id,
    )
    if not reserved:
        context.user_data.clear()
        await update.effective_message.reply_text(
            "⚠️ This payment screenshot was already submitted. "
            "Please send a new genuine payment proof."
        )
        return

    try:
        doc=await create_seller_payment(
            update.effective_user.id,
            plan_id,
            photo.file_id,
            context.user_data.get("seller_request_type","upgrade"),
        )
    except Exception:
        await release_payment_fingerprint(
            "seller",
            0,
            fingerprint,
            update.effective_user.id,
        )
        logger.exception(
            "Seller plan payment creation failed seller_id=%s plan_id=%s",
            update.effective_user.id,
            plan_id,
        )
        await update.effective_message.reply_text(
            "❌ Payment submission failed temporarily. Please try again."
        )
        return

    await audit(
        "seller_plan_payment_submitted",
        update.effective_user.id,
        update.effective_user.id,
        {"payment_id":doc.get("payment_id")},
    )
    context.user_data.clear()
    await update.effective_message.reply_text(
        f"✅ Payment submitted. ID: {doc['payment_id']}\n"
        "Owner approval pending."
    )
    for aid in ADMIN_IDS:
        try:
            await context.bot.send_photo(aid,doc["file_id"],caption=f"🧾 Seller Plan Payment\nSeller: {doc['owner_id']}\nPlan: {doc['plan_name']}\nAmount: ₹{doc['amount']:g}\nID: {doc['payment_id']}",reply_markup=kb([[InlineKeyboardButton("✅ Approve",callback_data=f"subpay_ok_{doc['payment_id']}"),InlineKeyboardButton("❌ Reject",callback_data=f"subpay_no_{doc['payment_id']}")]]))
        except Exception: pass

def handlers():
    return [CallbackQueryHandler(callback,pattern=r"^(sub_mgmt_|subpay_).*"),MessageHandler(filters.PHOTO | filters.VIDEO | filters.Document.IMAGE | filters.Document.VIDEO,seller_photo),MessageHandler(filters.TEXT & ~filters.COMMAND,receive)]
