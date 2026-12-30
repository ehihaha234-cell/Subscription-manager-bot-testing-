from __future__ import annotations

from datetime import datetime
import logging

logger = logging.getLogger(__name__)

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, ContextTypes, MessageHandler, filters

from config import PUBLIC_BASE_URL
from database.admins import is_admin
from database.official_links import get_official_links
from database.payment_gateways import (
    SUPPORTED_GATEWAYS,
    create_gateway_transaction,
    gateway_is_ready,
    gateway_missing_fields,
    gateway_history,
    get_gateway_config,
    save_gateway_config,
    set_gateway_preferences,
    update_gateway_transaction,
)
from database.seller_subscriptions import get_paid_plan
from services.payment_gateways import GatewayError, create_checkout, test_gateway_connection


def _kb(rows):
    return InlineKeyboardMarkup(rows)


def _scope_owner(update: Update, scope: str) -> int:
    return 0 if scope == "owner" else int(update.effective_user.id)


def _status_icon(value: bool) -> str:
    return "✅" if value else "❌"


def _masked(value: str | None) -> str:
    value = str(value or "").strip()
    if not value:
        return "Not added"
    if len(value) <= 8:
        return "Added"
    return f"Added (…{value[-4:]})"


def _webhook_url(scope: str, owner_id: int) -> str:
    if not PUBLIC_BASE_URL:
        return "PUBLIC_BASE_URL is not configured"
    return f"{PUBLIC_BASE_URL}/webhooks/razorpay/{scope}/{int(owner_id)}"


def _webhook_setup_text(scope: str, owner_id: int, gcfg: dict) -> str:
    received = gcfg.get("last_webhook_received_at")
    received_text = "Received ✅" if received else "Not received yet ⚪"
    return (
        "🔗 Razorpay Webhook Setup\n\n"
        "Your unique webhook URL has been generated automatically.\n\n"
        f"Webhook URL:\n{_webhook_url(scope, owner_id)}\n\n"
        "Required Events:\n"
        "• payment.captured\n"
        "• order.paid\n"
        "• payment_link.paid\n\n"
        f"Webhook Secret: {'Added ✅' if gcfg.get('webhook_secret') else 'Not added ❌'}\n"
        f"Last valid webhook: {received_text}"
    )


def _webhook_keyboard(scope: str):
    return _kb([
        [InlineKeyboardButton("🧪 Test Webhook", callback_data=f"pgcfg_{scope}_razorpay_testwebhook")],
        [InlineKeyboardButton("📖 Setup Guide", callback_data=f"pgcfg_{scope}_razorpay_guide")],
        [InlineKeyboardButton("⬅ Back", callback_data=f"pgcfg_{scope}_razorpay")],
    ])


def _guide_text() -> str:
    return (
        "📖 Razorpay Webhook Setup Guide\n\n"
        "1. Log in to your Razorpay Dashboard.\n"
        "2. Open Settings → Webhooks.\n"
        "3. Tap Add New Webhook.\n"
        "4. Copy the Webhook URL shown on the Webhook Setup page and paste it in Razorpay.\n"
        "5. Create a strong Webhook Secret.\n"
        "6. Select payment.captured, order.paid and payment_link.paid.\n"
        "7. Save the webhook.\n"
        "8. Return to the Razorpay page in this bot.\n"
        "9. Tap Set Webhook Secret and paste the same secret.\n"
        "10. Open Webhook Setup and tap Test Webhook.\n\n"
        "Important: Razorpay Key Secret and Webhook Secret are different."
    )


def _payment_header(scope: str, cfg: dict) -> str:
    gateways = cfg.get("gateways") or {}
    rz = gateways.get("razorpay") or {}
    cf = gateways.get("cashfree") or {}
    pu = gateways.get("payu") or {}
    gram = gateways.get("gram") or {}
    instent = gateways.get("instent") or {}
    return (
        "🌐 Automatic Payment Gateways\n\n"
        f"{_status_icon(bool(rz.get('enabled')))} Razorpay: {'Enabled' if rz.get('enabled') else 'Disabled'} | Credentials: {'Added' if rz.get('key_id') and rz.get('key_secret') else 'Not added'}\n"
        f"{_status_icon(bool(cf.get('enabled')))} Cashfree: {'Enabled' if cf.get('enabled') else 'Disabled'} | Credentials: {'Added' if cf.get('client_id') and cf.get('client_secret') else 'Not added'}\n"
        f"{_status_icon(bool(pu.get('enabled')))} PayU: {'Enabled' if pu.get('enabled') else 'Disabled'} | Credentials: {'Added' if pu.get('client_id') and pu.get('client_secret') and pu.get('merchant_id') else 'Not added'}\n"
        f"{_status_icon(bool(gram.get('enabled')))} Gram UPI: {'Enabled' if gram.get('enabled') else 'Disabled'} | API Key: {'Added' if gram.get('api_key') else 'Not added'}\n"
        f"{_status_icon(bool(instent.get('enabled')))} Instent: {'Enabled' if instent.get('enabled') else 'Disabled'} | Credentials: {'Added' if instent.get('merchant_id') and instent.get('merchant_email') and instent.get('api_secret') else 'Not added'}"
    )


def _home_keyboard(scope: str, cfg: dict):
    gateways = cfg.get("gateways") or {}
    rows = []
    for name, title in (("razorpay", "Razorpay"), ("cashfree", "Cashfree"), ("payu", "PayU"), ("gram", "Gram UPI"), ("instent", "Instent")):
        enabled = bool((gateways.get(name) or {}).get("enabled"))
        rows.append([InlineKeyboardButton(
            f"{'✅' if enabled else '❌'} {title}",
            callback_data=f"pgcfg_{scope}_{name}",
        )])
    rows += [
        [InlineKeyboardButton("📜 Gateway History", callback_data=f"pgcfg_{scope}_history")],
        [InlineKeyboardButton("⬅ Back", callback_data="sub_mgmt_payment" if scope == "owner" else "a_payment")],
    ]
    return _kb(rows)


def _gram_webhook_url(scope: str, owner_id: int) -> str:
    if not PUBLIC_BASE_URL:
        return "PUBLIC_BASE_URL is not configured"
    return f"{PUBLIC_BASE_URL}/webhooks/gram/{scope}/{int(owner_id)}"


def _gram_webhook_text(scope: str, owner_id: int, gcfg: dict) -> str:
    active = bool(gcfg.get("webhook_enabled") and gcfg.get("webhook_secret"))
    text = (
        "🔗 Gram UPI Webhook Setup\n\n"
        f"Status: {'Configured ✅' if active else 'Not configured (API polling mode) ⚪'}\n\n"
    )
    if active:
        text += (
            f"Webhook URL:\n{_gram_webhook_url(scope, owner_id)}\n\n"
            "Add this URL in your Gram provider dashboard and use the same Webhook Secret.\n\n"
        )
    else:
        text += "Set Webhook Secret to activate webhook mode. The setup URL will appear after configuration.\n\n"
    text += (
        "With Webhook: successful payment is verified from the webhook; regular polling is disabled. "
        "At QR expiry, one final API verification is performed as a fallback.\n\n"
        "Without Webhook: automatic API polling runs at 5, 10, 20, 30 and then every 30 seconds."
    )
    return text


def _gateway_keyboard(scope: str, gateway: str, enabled: bool, mode: str = "live", webhook_configured: bool = False):
    rows = [
        [InlineKeyboardButton("⛔ Disable" if enabled else "✅ Enable", callback_data=f"pgcfg_{scope}_{gateway}_toggle")],
        [InlineKeyboardButton("🔑 Set / Replace Credentials", callback_data=f"pgcfg_{scope}_{gateway}_credentials")],
    ]
    if gateway in {"cashfree", "payu"}:
        selected_mode = "test" if str(mode or "live").lower() == "test" else "live"
        next_mode = "live" if selected_mode == "test" else "test"
        mode_label = "TEST / SANDBOX" if selected_mode == "test" else "LIVE"
        rows.append([InlineKeyboardButton(f"🧪 Mode: {mode_label} (tap to switch)", callback_data=f"pgcfg_{scope}_{gateway}_mode_{next_mode}")])
    if gateway == "gram":
        rows += [
            [InlineKeyboardButton("🔗 Set Webhook (Optional)", callback_data=f"pgcfg_{scope}_gram_webhook")],
        ]
        if webhook_configured:
            rows.append([InlineKeyboardButton("🗑 Remove Webhook", callback_data=f"pgcfg_{scope}_gram_removewebhook")])
    if gateway == "razorpay":
        rows += [
            [InlineKeyboardButton("🔐 Set Webhook Secret", callback_data=f"pgcfg_{scope}_razorpay_field_webhook_secret")],
            [InlineKeyboardButton("🔗 Webhook Setup", callback_data=f"pgcfg_{scope}_razorpay_webhook")],
        ]
    rows += [
        [InlineKeyboardButton("🔎 Validate Settings" if gateway == "payu" else "✅ Test Connection", callback_data=f"pgcfg_{scope}_{gateway}_test")],
        [InlineKeyboardButton("⬅ Back", callback_data=f"pgcfg_{scope}_home")],
    ]
    return _kb(rows)


def _gateway_header(scope: str, gateway: str, gcfg: dict, owner_id: int = 0) -> str:
    if gateway == "razorpay":
        credential_lines = (
            f"Key ID: {_masked(gcfg.get('key_id'))}\n"
            f"Key Secret: {'Added' if gcfg.get('key_secret') else 'Not added'}\n"
            f"Webhook URL: {'Generated ✅' if PUBLIC_BASE_URL else 'Not available ❌'}\n"
            f"Webhook Secret: {'Added ✅' if gcfg.get('webhook_secret') else 'Not added ❌'}"
        )
    elif gateway == "gram":
        webhook_active = bool(gcfg.get("webhook_enabled") and gcfg.get("webhook_secret"))
        credential_lines = (
            f"API Key: {'Added ✅' if gcfg.get('api_key') else 'Not added ❌'}\n"
            f"Environment: {'TEST / SANDBOX' if str(gcfg.get('api_key') or '').startswith('test_') else 'LIVE'}\n"
            f"Webhook: {'Configured ✅' if webhook_active else 'Optional / Not configured'}\n"
            + ("" if webhook_active else "⚠️ Without webhook, more Gram API requests and slight verification delay.")
        )
    elif gateway == "instent":
        credential_lines = (
            f"Merchant ID: {_masked(gcfg.get('merchant_id'))}\n"
            f"Merchant Email: {_masked(gcfg.get('merchant_email'))}\n"
            f"API Secret: {'Added' if gcfg.get('api_secret') else 'Not added'}\n"
            + (f"Payin Callback URL: {PUBLIC_BASE_URL.rstrip('/')}/webhooks/instent/{scope}/{int(owner_id)}\n" if PUBLIC_BASE_URL else "Callback URL: not available\n")
            + "API: LIVE"
        )
    elif gateway == "payu":
        credential_lines = (
            f"Client ID: {_masked(gcfg.get('client_id'))}\n"
            f"Client Secret: {'Added' if gcfg.get('client_secret') else 'Not added'}\n"
            f"Merchant ID: {_masked(gcfg.get('merchant_id'))}\n"
            f"Mode: {'TEST / SANDBOX' if str(gcfg.get('mode') or 'live').lower() == 'test' else 'LIVE'}"
        )
    else:
        credential_lines = (
            f"Client ID: {_masked(gcfg.get('client_id'))}\n"
            f"Client Secret: {'Added' if gcfg.get('client_secret') else 'Not added'}\n"
            f"Mode: {'TEST / SANDBOX' if str(gcfg.get('mode') or 'live').lower() == 'test' else 'LIVE'}"
        )
    return (
        f"💳 {gateway.title()}\n\n"
        f"Status: {'Enabled ✅' if gcfg.get('enabled') else 'Disabled ❌'}\n"
        f"{credential_lines}"
    )


def _credential_help(gateway: str) -> str:
    return {
        "instent": "Send in one message:\nMERCHANT_ID | MERCHANT_EMAIL | API_SECRET\n\nAPI Secret is stored encrypted on the server.",
        "razorpay": "Send in one message:\nKEY_ID | KEY_SECRET",
        "cashfree": "Send in one message:\nAPP_ID | SECRET_KEY",
        "payu": "Send in one message:\nCLIENT_ID | CLIENT_SECRET | MERCHANT_ID\n\nUse credentials from the same PayU environment (Test or Live). The Client Secret is stored encrypted.",
        "gram": "Send your Gram UPI API Key in one message.\n\nTest keys start with test_. Your API key is stored encrypted. Do not share it with anyone.",
    }[gateway]


async def gateway_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    parts = q.data.split("_")
    if len(parts) < 3:
        return
    scope = parts[1]
    if scope not in {"owner", "seller"}:
        return
    if scope == "owner" and not await is_admin(q.from_user.id):
        await q.answer("Owner only", show_alert=True)
        return
    owner_id = _scope_owner(update, scope)
    action = "_".join(parts[2:])
    cfg = await get_gateway_config(scope, owner_id, decrypt=True)

    if action == "home":
        await q.edit_message_text(
            _payment_header(scope, cfg),
            reply_markup=_home_keyboard(scope, cfg),
        )
        return

    # Old callback kept for compatibility; the Default/Manual page has been removed.
    if action == "default":
        await q.edit_message_text(
            _payment_header(scope, cfg),
            reply_markup=_home_keyboard(scope, cfg),
        )
        return

    if action == "manualtoggle":
        cfg = await set_gateway_preferences(scope, owner_id, manual_enabled=not cfg.get("manual_enabled", True))
        await q.edit_message_text(_payment_header(scope, cfg), reply_markup=_home_keyboard(scope, cfg))
        return

    if action.startswith("setdefault_"):
        gateway = action.replace("setdefault_", "")
        if gateway != "manual" and not (cfg.get("gateways") or {}).get(gateway, {}).get("enabled"):
            await q.answer("Enable this gateway first", show_alert=True)
            return
        await set_gateway_preferences(scope, owner_id, default_gateway=gateway)
        await q.edit_message_text(f"✅ Default gateway: {gateway.title()}", reply_markup=_home_keyboard(scope))
        return

    if action == "history":
        items = await gateway_history(scope, owner_id, 25)
        lines = ["📜 Gateway Payment History", ""]
        for tx in items:
            lines.append(f"• {tx.get('transaction_id')}\n  {tx.get('gateway','-').title()} | ₹{tx.get('amount',0):g} | {tx.get('status','-')}")
        await q.edit_message_text("\n".join(lines) if items else "📜 No gateway payments yet.", reply_markup=_home_keyboard(scope))
        return

    gateway = action.split("_", 1)[0]
    if gateway not in SUPPORTED_GATEWAYS:
        return
    gcfg = (cfg.get("gateways") or {}).get(gateway) or {}
    suffix = action[len(gateway):].lstrip("_")

    if not suffix:
        await q.edit_message_text(
            _gateway_header(scope, gateway, gcfg, owner_id),
            reply_markup=_gateway_keyboard(scope, gateway, bool(gcfg.get("enabled")), str(gcfg.get("mode") or "live"), bool(gcfg.get("webhook_enabled") and gcfg.get("webhook_secret"))),
        )
        return

    if suffix == "toggle":
        enable = not bool(gcfg.get("enabled"))
        if enable and not gateway_is_ready(gateway, gcfg):
            missing = ", ".join(gateway_missing_fields(gateway, gcfg))
            await q.answer(f"Set credentials first: {missing}", show_alert=True)
            return
        cfg = await save_gateway_config(scope, owner_id, gateway, {"enabled": enable})
        gcfg = (cfg.get("gateways") or {}).get(gateway) or {}
        await q.edit_message_text(_gateway_header(scope, gateway, gcfg, owner_id), reply_markup=_gateway_keyboard(scope, gateway, enable, str(gcfg.get("mode") or "live"), bool(gcfg.get("webhook_enabled") and gcfg.get("webhook_secret"))))
        return

    if suffix.startswith("mode_") and gateway in {"cashfree", "payu"}:
        requested_mode = suffix.split("_", 1)[1].strip().lower()
        if requested_mode not in {"test", "live"}:
            await q.answer("Invalid mode", show_alert=True)
            return
        cfg = await save_gateway_config(scope, owner_id, gateway, {"mode": requested_mode})
        gcfg = (cfg.get("gateways") or {}).get(gateway) or {}
        await q.edit_message_text(_gateway_header(scope, gateway, gcfg, owner_id), reply_markup=_gateway_keyboard(scope, gateway, bool(gcfg.get("enabled")), str(gcfg.get("mode") or "live"), bool(gcfg.get("webhook_enabled") and gcfg.get("webhook_secret"))))
        return

    if gateway == "razorpay" and suffix == "webhook":
        try:
            await q.edit_message_text(
                _webhook_setup_text(scope, owner_id, gcfg),
                reply_markup=_webhook_keyboard(scope),
                disable_web_page_preview=True,
            )
        except Exception:
            logger.exception(
                "Razorpay webhook setup page failed scope=%s owner_id=%s",
                scope, owner_id,
            )
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=_webhook_setup_text(scope, owner_id, gcfg),
                reply_markup=_webhook_keyboard(scope),
                disable_web_page_preview=True,
            )
        return

    if gateway == "razorpay" and suffix == "guide":
        links = await get_official_links()
        rows = []
        support_url = links.get("support")
        if support_url:
            rows.append([InlineKeyboardButton("💬 Contact Support", url=support_url)])
        rows.append([InlineKeyboardButton("⬅ Back", callback_data=f"pgcfg_{scope}_razorpay_webhook")])
        await q.edit_message_text(_guide_text(), reply_markup=_kb(rows))
        return

    if gateway == "razorpay" and suffix == "testwebhook":
        cfg = await get_gateway_config(scope, owner_id, decrypt=True)
        gcfg = (cfg.get("gateways") or {}).get("razorpay") or {}
        last_received = gcfg.get("last_webhook_received_at")
        if last_received:
            when = last_received.strftime("%Y-%m-%d %H:%M UTC") if isinstance(last_received, datetime) else str(last_received)
            text = (
                "✅ Test Webhook Received\n\n"
                "A valid Razorpay webhook signature was received successfully.\n"
                f"Last received: {when}"
            )
        else:
            text = (
                "🧪 Razorpay Webhook Test\n\n"
                "No valid webhook has been received yet.\n\n"
                "Send a test webhook from Razorpay Dashboard or complete a test payment, then tap Check Again."
            )
        await q.edit_message_text(
            text,
            reply_markup=_kb([
                [InlineKeyboardButton("🔄 Check Again", callback_data=f"pgcfg_{scope}_razorpay_testwebhook")],
                [InlineKeyboardButton("📖 Setup Guide", callback_data=f"pgcfg_{scope}_razorpay_guide")],
                [InlineKeyboardButton("⬅ Back", callback_data=f"pgcfg_{scope}_razorpay_webhook")],
            ]),
        )
        return

    if gateway == "gram" and suffix == "webhook":
        await q.edit_message_text(
            _gram_webhook_text(scope, owner_id, gcfg),
            reply_markup=_kb([
                [InlineKeyboardButton("🔑 Set Webhook Secret", callback_data=f"pgcfg_{scope}_gram_field_webhook_secret")],
                *([[InlineKeyboardButton("🗑 Remove Webhook", callback_data=f"pgcfg_{scope}_gram_removewebhook")]] if gcfg.get("webhook_secret") else []),
                [InlineKeyboardButton("⬅ Back", callback_data=f"pgcfg_{scope}_gram")],
            ]),
            disable_web_page_preview=True,
        )
        return

    if gateway == "gram" and suffix == "removewebhook":
        cfg = await save_gateway_config(scope, owner_id, "gram", {
            "webhook_secret": "",
            "webhook_enabled": False,
        })
        gcfg = (cfg.get("gateways") or {}).get("gram") or {}
        await q.edit_message_text(
            _gateway_header(scope, "gram", gcfg, owner_id),
            reply_markup=_gateway_keyboard(scope, "gram", bool(gcfg.get("enabled")), str(gcfg.get("mode") or "live"), bool(gcfg.get("webhook_enabled") and gcfg.get("webhook_secret"))),
        )
        return

    if suffix == "test":
        try:
            result = await test_gateway_connection(scope, owner_id, gateway)
            await q.edit_message_text(
                f"✅ {gateway.title()} connection successful.\n\n"
                f"Mode: {'TEST / SANDBOX' if result.get('mode') == 'test' else 'LIVE'}\n" + ("PayU OAuth credentials and Payment Links API access verified." if gateway == "payu" else ("API key format saved. Gram verifies it when the first QR is created; no live test payment was created." if gateway == "gram" else ("Instent JWT authentication verified. No payment was created." if gateway == "instent" else "Account/API access verified."))),
                reply_markup=_gateway_keyboard(scope, gateway, bool(gcfg.get("enabled")), str(gcfg.get("mode") or "live"), bool(gcfg.get("webhook_enabled") and gcfg.get("webhook_secret"))),
            )
        except GatewayError as exc:
            await q.edit_message_text(
                f"❌ {gateway.title()} connection failed.\n\n{exc}",
                reply_markup=_gateway_keyboard(scope, gateway, bool(gcfg.get("enabled")), str(gcfg.get("mode") or "live"), bool(gcfg.get("webhook_enabled") and gcfg.get("webhook_secret"))),
            )
        return

    if suffix.startswith("field_"):
        field = suffix.replace("field_", "", 1)
        allowed = {
            "razorpay": {"key_id", "key_secret", "webhook_secret"},
            "cashfree": {"client_id", "client_secret"},
            "payu": {"client_id", "client_secret", "merchant_id"},
            "gram": {"api_key", "webhook_secret"},
            "instent": {"merchant_id", "merchant_email", "api_secret"},
        }
        if field not in allowed.get(gateway, set()):
            return
        labels = {
            "key_id": "Razorpay Key ID", "key_secret": "Razorpay Key Secret",
            "webhook_secret": "Razorpay Webhook Secret",
            "client_id": "Cashfree App ID / Client ID",
            "client_secret": "Cashfree Secret Key",
            "phone": "Phone number",
            "merchant_id": "PayU Merchant ID",
            "client_id": "PayU Client ID",
            "client_secret": "PayU Client Secret",
            "api_key": "Gram UPI API Key",
            "webhook_secret": "Gram UPI Webhook Secret",
            "api_secret": "Instent API Secret",
        }
        context.user_data["pgcfg_wait"] = {"scope": scope, "owner_id": owner_id, "gateway": gateway, "field": field}
        await q.edit_message_text(
            f"Send {labels[field]} in one message.\n\nFor security, your message will be deleted after saving.",
            reply_markup=_kb([[InlineKeyboardButton("⬅ Back", callback_data=f"pgcfg_{scope}_{gateway}")]]),
        )
        return

    if suffix == "credentials":
        context.user_data["pgcfg_wait"] = {"scope": scope, "owner_id": owner_id, "gateway": gateway}
        await q.edit_message_text(_credential_help(gateway), reply_markup=_kb([[InlineKeyboardButton("⬅ Back", callback_data=f"pgcfg_{scope}_{gateway}")]]))
        return


async def gateway_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    instent_state = context.user_data.get("instent_seller_plan_checkout")
    if instent_state:
        raw_details = (update.effective_message.text or "").strip()
        values = [part.strip() for part in raw_details.split("|", 1)]
        mobile = "".join(ch for ch in values[1] if ch.isdigit()) if len(values) == 2 else ""
        if len(values) != 2 or "@" not in values[0] or len(mobile) != 10:
            await update.effective_message.reply_text("❌ Invalid format. Send: EMAIL | 10-digit MOBILE")
            return
        plan = await get_paid_plan(str(instent_state.get("plan_id") or ""))
        context.user_data.pop("instent_seller_plan_checkout", None)
        if not plan:
            await update.effective_message.reply_text("⚠️ This plan is no longer available. Please select it again.")
            return
        tx = await create_gateway_transaction(
            scope="owner", owner_id=0, payer_user_id=update.effective_user.id,
            gateway="instent", amount=float(plan.get("price", 0)), currency="INR",
            purpose="seller_plan", reference_id=str(instent_state.get("plan_id") or ""),
            metadata={
                "plan_id": str(instent_state.get("plan_id") or ""),
                "request_type": str(instent_state.get("request_type") or ""),
                "description": f"Seller {plan.get('name')} plan",
                "customer_name": str(getattr(update.effective_user, "full_name", "") or "Telegram Customer")[:60],
                "customer_email": values[0], "customer_mobile": mobile,
            },
        )
        try:
            checkout = await create_checkout(tx)
            await update_gateway_transaction(tx["transaction_id"], payer_email=values[0], payer_mobile=mobile)
            await update.effective_message.reply_text(
                f"💳 Instent Secure Payment\n\nPlan: {plan.get('name')}\nAmount: ₹{float(plan.get('price', 0)):g}\nOrder ID: {checkout.get('instent_order_id')}\n\nComplete payment using the secure payment page. Your seller plan will activate automatically after server verification.",
                reply_markup=_kb([[InlineKeyboardButton("💳 Pay Now", url=checkout.get("checkout_url"))], [InlineKeyboardButton("⬅ Back", callback_data="seller_upgrade_plan")]]),
                disable_web_page_preview=True,
            )
        except Exception as exc:
            await update_gateway_transaction(tx["transaction_id"], status="failed", failure_reason=str(exc)[:500])
            logger.exception("Instent seller-plan checkout failed transaction_id=%s", tx.get("transaction_id"))
            await update.effective_message.reply_text("⚠️ Instent payment page is currently unavailable. Please choose another payment method or try again later.")
        return
    state = context.user_data.get("pgcfg_wait")
    if not state:
        return
    if state["scope"] == "owner" and not await is_admin(update.effective_user.id):
        return
    raw = (update.effective_message.text or "").strip()
    values = [x.strip() for x in raw.split("|")]
    gateway = state["gateway"]
    try:
        if state.get("field"):
            if not raw:
                raise ValueError("Value cannot be empty")
            payload = {state["field"]: raw}
        elif gateway == "razorpay" and len(values) == 2:
            payload = {"key_id": values[0], "key_secret": values[1]}
        elif gateway == "cashfree" and len(values) == 2:
            payload = {"client_id": values[0], "client_secret": values[1]}
        elif gateway == "payu" and len(values) == 3:
            payload = {"client_id": values[0], "client_secret": values[1], "merchant_id": values[2]}
        elif gateway == "gram" and len(values) == 1:
            payload = {"api_key": values[0]}
        elif gateway == "instent" and len(values) == 3:
            payload = {"merchant_id": values[0], "merchant_email": values[1], "api_secret": values[2]}
        else:
            raise ValueError("Invalid format")
        if gateway == "gram" and state.get("field") == "webhook_secret":
            payload["webhook_enabled"] = True
        cfg = await save_gateway_config(state["scope"], state["owner_id"], gateway, payload)
        context.user_data.pop("pgcfg_wait", None)
        try:
            await update.effective_message.delete()
        except Exception:
            pass
        gcfg = (cfg.get("gateways") or {}).get(gateway) or {}
        if gateway == "gram" and state.get("field") == "webhook_secret":
            text = _gram_webhook_text(state["scope"], state["owner_id"], gcfg)
            markup = _kb([
                [InlineKeyboardButton("🗑 Remove Webhook", callback_data=f"pgcfg_{state['scope']}_gram_removewebhook")],
                [InlineKeyboardButton("⬅ Back", callback_data=f"pgcfg_{state['scope']}_gram")],
            ])
        else:
            text = _gateway_header(state["scope"], gateway, gcfg, int(state["owner_id"]))
            markup = _gateway_keyboard(state["scope"], gateway, bool(gcfg.get("enabled")), str(gcfg.get("mode") or "live"), bool(gcfg.get("webhook_enabled") and gcfg.get("webhook_secret")))
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=text,
            reply_markup=markup,
            disable_web_page_preview=True,
        )
    except Exception as exc:
        await update.effective_message.reply_text(f"❌ Could not save: {exc}\n\n{_credential_help(gateway)}")


async def seller_plan_gateway_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    # pgsp_<gateway>_<request_type>_<plan_id>
    try:
        _, gateway, request_type, plan_id = q.data.split("_", 3)
    except ValueError:
        return
    plan = await get_paid_plan(plan_id)
    if not plan:
        await q.answer("Plan unavailable", show_alert=True)
        return
    if gateway == "instent":
        context.user_data["instent_seller_plan_checkout"] = {
            "plan_id": str(plan_id), "request_type": str(request_type),
        }
        await q.message.reply_text(
            "📧 Instent Payment Details\n\nPlease send your email and 10-digit mobile number in this format:\n\nEMAIL | MOBILE\n\nExample: name@example.com | 9876543210\n\nThese details are required by the payment provider to create your payment."
        )
        return
    tx = await create_gateway_transaction(
        scope="owner",
        owner_id=0,
        payer_user_id=q.from_user.id,
        gateway=gateway,
        amount=float(plan.get("price", 0)),
        currency="INR",
        purpose="seller_plan",
        reference_id=plan_id,
        metadata={"plan_id": plan_id, "request_type": request_type, "description": f"Seller {plan.get('name')} plan"},
    )
    try:
        checkout = await create_checkout(tx)
    except GatewayError as exc:
        # Technical details are sent privately to platform administrators only.
        try:
            from config import ADMIN_IDS
            for admin_id in ADMIN_IDS:
                try:
                    await context.bot.send_message(
                        chat_id=int(admin_id),
                        text=(
                            "⚠️ Owner Payment Gateway Checkout Failed\\n\\n"
                            f"Gateway: {gateway.title()}\\n"
                            f"Plan: {plan.get('name') or 'Seller plan'}\\n"
                            f"Customer ID: {int(q.from_user.id)}\\n"
                            f"Reason: {str(exc)[:1200]}"
                        ),
                    )
                except Exception:
                    logger.exception("Could not notify platform admin about checkout failure")
        except Exception:
            logger.exception("Could not dispatch owner gateway failure notification")
        current_cfg = await get_gateway_config("owner", 0, decrypt=False)
        current_gateways = dict(current_cfg.get("gateways") or {})
        fallback_rows = [
            [InlineKeyboardButton(
                f"💳 {candidate.title()}",
                callback_data=f"pgsp_{candidate}_{request_type}_{plan_id}",
            )]
            for candidate in SUPPORTED_GATEWAYS
            if candidate != gateway and bool((current_gateways.get(candidate) or {}).get("enabled"))
        ]
        fallback_rows.append([InlineKeyboardButton("⬅ Back", callback_data="seller_upgrade_plan")])
        await q.edit_message_text(
            "⚠️ Payment Not Available",
            reply_markup=_kb(fallback_rows),
        )
        return
    if gateway == "gram":
        qr_url = str(checkout.get("qr_image_url") or "").strip()
        if not qr_url.startswith("https://gateway.anujbots.in/"):
            await q.edit_message_text(
                "❌ Gram QR image was not returned. Please try again.",
                reply_markup=_kb([[InlineKeyboardButton("⬅ Back", callback_data="seller_upgrade_plan")]]),
            )
            return
        valid_seconds = max(1, int(checkout.get("gram_valid_seconds") or 300))
        countdown = f"{valid_seconds // 60:02d}:{valid_seconds % 60:02d}"
        caption = (
            f"💳 UPI PAYMENT\n\n"
            f"Plan: {plan.get('name')}\n"
            f"Amount: ₹{float(checkout.get('gram_amount') or plan.get('price', 0)):g}\n"
            f"Order ID: {checkout.get('gram_order_id') or tx['transaction_id']}\n\n"
            "📱 Scan QR to Pay\n"
            "Use any UPI app to scan this QR code.\n\n"
            f"⏳ Time remaining: {countdown}\n\n"
            "✅ Automatic Payment Verification\n"
            "Your plan activates automatically after successful payment."
        )
        try:
            await q.message.delete()
        except Exception:
            pass
        sent = await context.bot.send_photo(
            chat_id=q.message.chat_id,
            photo=qr_url,
            caption=caption,
            reply_markup=_kb([[InlineKeyboardButton("⬅ Back", callback_data="seller_upgrade_plan")]]),
        )
        await update_gateway_transaction(
            tx["transaction_id"],
            payment_message_chat_id=int(sent.chat_id),
            payment_message_id=int(sent.message_id),
            payment_message_type="photo",
            payment_bot_id=int(context.bot.id),
        )
        return

    url = checkout.get("checkout_url")
    await q.edit_message_text(
        f"💳 {gateway.title()} Payment\n\nPlan: {plan.get('name')}\nAmount: ₹{plan.get('price',0):g}\nTransaction: {tx['transaction_id']}\n\nPayment successful hone ke baad plan automatically activate hoga.",
        reply_markup=_kb([[InlineKeyboardButton("💳 Pay Now", url=url)], [InlineKeyboardButton("⬅ Back", callback_data="seller_upgrade_plan")]]),
    )


def handlers():
    return [
        CallbackQueryHandler(gateway_callback, pattern=r"^pgcfg_(owner|seller)_.*$"),
        CallbackQueryHandler(seller_plan_gateway_callback, pattern=r"^pgsp_.*$"),
        MessageHandler(filters.TEXT & ~filters.COMMAND, gateway_text),
    ]
