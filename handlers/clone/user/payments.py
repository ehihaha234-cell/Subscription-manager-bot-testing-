"""Feature callback handler extracted from the legacy clone callback router."""

from handlers.common.clone_context import *
from database.payment_gateways import (
    update_gateway_transaction,
    claim_razorpay_qr_pool_entry,
    cache_razorpay_qr_telegram_file_id,
)
from services.payment_gateways import cancel_previous_razorpay_qr_for_same_plan
from handlers.common.feature_navigation import feature_back_callback
from database.seller_subscriptions import save_pending_limit_selection
import io
import time
from datetime import datetime, timezone
import qrcode
from utils.manual_payment import compose_manual_payment_text


def _business_send_kwargs(query):
    """Attach Business connection only when payment was opened from a Business chat."""
    message = getattr(query, "message", None)
    connection_id = getattr(message, "business_connection_id", None)
    return {"business_connection_id": str(connection_id)} if connection_id else {}



async def _notify_seller_gateway_failure(bot, owner_id: int, gateway: str, reason: str, plan: dict, payer_id: int):
    """Send the technical checkout failure privately to this clone's seller only."""
    try:
        await bot.send_message(
            chat_id=int(owner_id),
            text=(
                "⚠️ Payment Gateway Checkout Failed\n\n"
                f"Gateway: {gateway.title()}\n"
                f"Plan: {str(plan.get('name') or 'Plan')}\n"
                f"Customer ID: {int(payer_id)}\n"
                f"Reason: {str(reason)[:1200]}"
            ),
        )
    except Exception:
        logger.exception("Could not notify seller about gateway checkout failure owner_id=%s gateway=%s", owner_id, gateway)

def _razorpay_qr_photo(checkout: dict):
    """Build the QR locally from Razorpay's returned UPI URI; no image download."""
    content = str(checkout.get("qr_image_content") or "").strip()
    if not content:
        return None
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=4,
    )
    qr.add_data(content)
    qr.make(fit=True)
    image = qr.make_image()
    stream = io.BytesIO()
    image.save(stream, format="PNG", optimize=True)
    stream.seek(0)
    stream.name = "razorpay_qr.png"
    return stream


async def _claim_precreated_razorpay_qr(tx: dict, plan: dict, owner: int, currency: str) -> dict | None:
    pool = await claim_razorpay_qr_pool_entry(
        owner, str(plan["plan_id"]), float(plan["price"]), currency, str(tx["transaction_id"]),
        bot_id=int((tx.get("metadata") or {}).get("bot_id") or 0),
    )
    if not pool:
        return None
    checkout = {
        "gateway_order_id": str(pool.get("qr_code_id") or ""),
        "checkout_url": str(pool.get("image_url") or ""),
        "qr_code_id": str(pool.get("qr_code_id") or ""),
        "qr_image_url": str(pool.get("image_url") or ""),
        "qr_image_content": str(pool.get("image_content") or ""),
        "telegram_file_id": str(pool.get("telegram_file_id") or ""),
        "qr_close_by": int(pool.get("qr_close_by") or 0),
        "checkout_mode": "upi_qr",
        "gateway_response": pool.get("gateway_response") or {},
        "status": "pending",
    }
    await update_gateway_transaction(tx["transaction_id"], **checkout)
    return checkout


async def start_instent_customer_checkout(self, update, context, owner, plan, email, mobile):
    user = update.effective_user
    seller_account_id = self.seller_account(context)
    settings = await get_seller_settings(owner)
    currency = normalize_currency(settings.get('currency')) or 'INR'
    if currency != 'INR':
        await update.effective_message.reply_text('Instent supports INR payments only.')
        return
    tx = await create_gateway_transaction(
        scope='seller', owner_id=owner, payer_user_id=user.id, gateway='instent',
        amount=float(plan.get('price') or 0), currency=currency,
        purpose='child_subscription', reference_id=str(plan.get('plan_id') or ''),
        metadata={
            'plan_id': str(plan.get('plan_id') or ''), 'plan_name': str(plan.get('name') or 'Plan'),
            'customer_name': str(getattr(user, 'full_name', '') or 'Telegram Customer')[:60],
            'customer_email': email, 'customer_mobile': mobile,
            'description': f"{plan.get('name') or 'Plan'} subscription",
            'bot_id': int(context.application.bot_data.get('seller_bot_id') or 0),
            'data_owner_id': int(owner), 'seller_account_id': int(seller_account_id),
            'group_id': str(plan.get('group_id') or ''),
            'target_chat_ids': [int(x) for x in (plan.get('target_chat_ids') or [])],
        },
    )
    try:
        checkout = await create_checkout(tx)
        await update_gateway_transaction(tx['transaction_id'], payer_email=email, payer_mobile=mobile)
        await update.effective_message.reply_text(
            f"💳 Instent Secure Payment\n\nPlan: {plan.get('name')}\nAmount: ₹{float(plan.get('price') or 0):g}\nOrder ID: {checkout.get('instent_order_id')}\n\nComplete payment using the secure payment page. Subscription access will be activated automatically after server verification.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton('💳 Pay Now', url=checkout.get('checkout_url'))],
                [InlineKeyboardButton('⬅ Back', callback_data='c_payment_back')],
            ]),
            disable_web_page_preview=True,
        )
    except Exception as exc:
        await update_gateway_transaction(tx['transaction_id'], status='failed', failure_reason=str(exc)[:500])
        logger.exception('Instent checkout creation failed transaction_id=%s', tx.get('transaction_id'))
        await update.effective_message.reply_text('⚠️ Instent payment page is currently unavailable. Please choose another payment method or try again later.')


async def handle(self, update, context, q, owner, action):
    back_keyboard = self.back(feature_back_callback(context))
    if action.startswith('c_select_'):
        # The current message is the exact plan list the user came from.
        # Store its markup so Payment -> Back can restore that same list.
        try:
            if q.message is not None:
                context.user_data['selected_child_plans_back_markup'] = q.message.reply_markup
                context.user_data['selected_child_plans_back_chat_id'] = int(q.message.chat_id)
        except Exception:
            pass
        plan = await get_plan(owner, action.replace('c_select_', ''))
        if not plan:
            await q.answer('Plan not found', show_alert=True)
            return True

        # Enforce capacity before opening any payment-method UI or starting QR work.
        # Only a live, non-removed subscription to this exact Plan Group is renewal.
        seller_account_id = self.seller_account(context)
        limit_status = await seller_subscriber_limit_status(
            seller_account_id,
            int(q.from_user.id),
            scope_owner_id=owner,
            group_id=str(plan.get("group_id") or ""),
        )
        if limit_status.get('at_limit') and not limit_status.get('already_active'):
            await save_pending_limit_selection(
                seller_account_id, owner, int(q.from_user.id),
                str(plan.get('plan_id') or action.replace('c_select_', '')),
                str(plan.get('name') or 'Plan'),
            )
            await self.notify_subscriber_limit(
                owner, int(q.from_user.id), plan.get('name'), plan.get('price'), plan=plan
            )
            await q.answer()
            await q.message.reply_text(
                '⚠️ Subscriber Limit Reached\n\nThe active subscriber limit has been reached.\nPlease wait for the admin approval.',
                reply_markup=back_keyboard,
            )
            return True

        context.user_data['selected_child_plan'] = plan
        bot_id = int(context.application.bot_data.get('seller_bot_id') or 0)
        # These reads are independent; fetch them together so the callback does
        # not wait through several sequential MongoDB round-trips.
        gateway_task = asyncio.create_task(get_gateway_config('seller', owner, decrypt=True))
        settings_task = asyncio.create_task(get_seller_settings(owner))
        qr_task = asyncio.create_task(get_bot_payment_media(bot_id)) if bot_id else None
        gateway_cfg, s, qr_media = await asyncio.gather(
            gateway_task,
            settings_task,
            qr_task if qr_task is not None else asyncio.sleep(0, result={"file_id": "", "media_type": "photo"}),
        )
        qr_file_id = str((qr_media or {}).get("file_id") or "")
        qr_media_type = str((qr_media or {}).get("media_type") or "photo")
        gateways = dict(gateway_cfg.get('gateways') or {})
        razorpay_settings = gateways.get('razorpay') or {}
        if (razorpay_settings.get('enabled') and
                str(razorpay_settings.get('checkout_mode') or 'payment_link').lower() == 'upi_qr' and
                bot_id):
            # Same plan: replace the user's previous QR. Other plans remain visible
            # and usable until their own QR expires.
            async def _cancel_previous_qr():
                try:
                    await cancel_previous_razorpay_qr_for_same_plan(
                        context.bot, owner, q.from_user.id, bot_id, str(plan['plan_id'])
                    )
                except Exception:
                    logger.exception('Could not replace previous Razorpay QR for same plan')
            asyncio.create_task(_cancel_previous_qr())
        if not qr_file_id:
            qr_file_id = str(s.get('upi_qr_file_id') or '')
            qr_media_type = str(s.get('upi_qr_media_type') or 'photo')
        if qr_media_type not in {'photo', 'video', 'image_document', 'video_document'}:
            qr_media_type = 'photo'
        currency = normalize_currency(s.get('currency')) or 'INR'
        enabled = [g for g in SUPPORTED_GATEWAYS if (gateways.get(g) or {}).get('enabled')]
        if currency != 'INR':
            enabled = []
        default_gateway = str(gateway_cfg.get('default_gateway') or '')
        if default_gateway in enabled:
            enabled.remove(default_gateway)
            enabled.insert(0, default_gateway)
        manual_enabled = bool(gateway_cfg.get('manual_enabled', True))
        stars_enabled = bool(gateway_cfg.get('stars_enabled', False))
        rows = []
        text = ''
        tracked_gateway_tx_id = None
        gateway_checkout_ready = False
        if enabled:
            gateway = enabled[0]
            tx = await create_gateway_transaction(
                scope='seller', owner_id=owner, payer_user_id=q.from_user.id,
                gateway=gateway, amount=float(plan['price']), currency=currency,
                purpose='child_subscription', reference_id=plan['plan_id'],
                metadata={
                    'plan_id': plan['plan_id'],
                    'plan_name': plan['name'],
                    'customer_name': str(getattr(q.from_user, 'full_name', '') or 'Telegram Customer')[:60],
                    'description': f"{plan['name']} subscription",
                    'bot_id': int(context.application.bot_data.get('seller_bot_id') or 0),
                    'data_owner_id': int(owner),
                    'seller_account_id': int(self.seller_account(context)),
                    'group_id': str(plan.get('group_id') or ''),
                    'target_chat_ids': [int(x) for x in (plan.get('target_chat_ids') or [])],
                },
            )
            tracked_gateway_tx_id = str(tx.get('transaction_id') or '')
            try:
                checkout = None
                if (gateway == 'razorpay' and
                        str(razorpay_settings.get('checkout_mode') or 'payment_link').lower() == 'upi_qr'):
                    checkout = await _claim_precreated_razorpay_qr(tx, plan, owner, currency)
                if checkout is None:
                    checkout = await create_checkout(tx)
                gateway_checkout_ready = bool(checkout and checkout.get('checkout_url'))
                if gateway == 'razorpay' and checkout.get('checkout_mode') == 'upi_qr':
                    image = None
                    image_url = str(checkout.get('qr_image_url') or checkout.get('checkout_url') or '')
                    cached_file_id = str(checkout.get('telegram_file_id') or '').strip()
                    if not cached_file_id:
                        image = _razorpay_qr_photo(checkout)
                        if image is None and not image_url:
                            raise GatewayError('Razorpay QR image was not returned')
                    close_by = int(checkout.get('qr_close_by') or 0)
                    remaining = max(1, int((close_by - time.time() + 59) // 60)) if close_by else 30
                    text = (
                        f"💳 Razorpay UPI Payment\n\n"
                        f"Plan: {plan['name']}\n"
                        f"Amount: ₹{float(checkout.get('gram_amount') or plan['price']):g}\n"
                        f"Transaction: {tx['transaction_id']}\n\n"
                        f"📱 Scan this QR with any UPI app.\n"
                        f"⏳ QR is valid for {remaining} minutes.\n"
                        f"✅ Payment will be verified automatically.\n"
                        f"You do not need to send a payment screenshot."
                    )
                    try:
                        await q.message.delete()
                    except TelegramError:
                        pass
                    sent = await context.bot.send_photo(
                        chat_id=q.message.chat_id,
                        photo=cached_file_id if cached_file_id else (image if image is not None else image_url),
                        caption=text,
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('⬅ Back', callback_data='c_payment_back')]]),
                        **_business_send_kwargs(q),
                    )
                    if not cached_file_id and getattr(sent, 'photo', None):
                        try:
                            await cache_razorpay_qr_telegram_file_id(
                                str(checkout.get('qr_code_id') or ''),
                                str(sent.photo[-1].file_id),
                            )
                        except Exception:
                            pass
                    await update_gateway_transaction(
                        tx['transaction_id'],
                        payment_message_chat_id=int(sent.chat_id),
                        payment_message_id=int(sent.message_id),
                        payment_message_type='photo',
                    )
                    return True

                if gateway == 'gram':
                    qr_url = str(checkout.get('qr_image_url') or '')
                    if not qr_url:
                        raise GatewayError('Gram QR image was not returned')
                    remaining = max(0, int(checkout.get('gram_valid_seconds') or 300))
                    countdown = f"{remaining // 60:02d}:{remaining % 60:02d}"
                    qr_text = (
                        f"💳 UPI PAYMENT\n\nPlan: {plan['name']}\n"
                        f"Amount: ₹{float(checkout.get('gram_amount') or plan['price']):g}\n"
                        f"Order ID: {checkout.get('gram_order_id') or tx['transaction_id']}\n\n"
                        "📱 Scan QR to Pay\n"
                        "Use any UPI app to scan this QR code.\n\n"
                        f"⏳ Time remaining: {countdown}\n\n"
                        "✅ Automatic Payment Verification\n"
                        "Your plan activates automatically after successful payment."
                    )
                    try:
                        await q.message.delete()
                    except TelegramError:
                        pass
                    gram_rows = [[InlineKeyboardButton('⬅ Back', callback_data='c_payment_back')]]
                    sent = await context.bot.send_photo(
                        chat_id=q.message.chat_id, photo=qr_url, caption=qr_text,
                        reply_markup=InlineKeyboardMarkup(gram_rows),
                        **_business_send_kwargs(q),
                    )
                    await update_gateway_transaction(
                        tx['transaction_id'], payment_message_chat_id=int(sent.chat_id),
                        payment_message_id=int(sent.message_id), payment_message_type='photo',
                        gram_screen_created_at=datetime.now(timezone.utc),
                    )
                    return True

                text = (
                    f"💳 {gateway.title()} Payment\n\n"
                    f"Plan: {plan['name']}\n"
                    f"Amount: {format_currency(currency, plan['price'])}\n"
                    f"Transaction: {tx['transaction_id']}\n\n"
                    f"Payment successful hone ke baad plan automatically activate hoga."
                )
                rows.append([InlineKeyboardButton('💳 Pay Now', url=checkout.get('checkout_url'))])
            except GatewayError as exc:
                await _notify_seller_gateway_failure(
                    context.bot, owner, gateway, str(exc), plan, int(q.from_user.id)
                )
                text = "⚠️ Payment Not Available"
                for fallback_gateway in enabled[1:]:
                    rows.append([InlineKeyboardButton(
                        f"💳 {fallback_gateway.title()}",
                        callback_data=f"c_pg_{fallback_gateway}_{plan['plan_id']}",
                    )])
        stars_price = int(plan.get('stars_price', 0) or 0)
        if stars_enabled and stars_price > 0:
            rows.append([InlineKeyboardButton(
                f'⭐ Pay {stars_price} Stars',
                callback_data=f"c_star_{plan['plan_id']}",
            )])
            stars_line = f"⭐ Telegram Stars: {stars_price}"
            text = f"{text}\n\n{stars_line}" if text else (
                f"💳 Payment\n\nPlan: {plan['name']}\n{stars_line}"
            )
        if manual_enabled:
            manual_text = compose_manual_payment_text(
                header=s.get('manual_payment_header') or '',
                title='💳 Manual Payment',
                plan=str(plan['name']),
                amount=format_currency(currency, plan['price']),
                duration=str(plan['duration_text']),
                upi_id=s.get('upi_id') or '',
                upi_name=s.get('upi_name') or '',
                footer='Pay the amount and send your payment screenshot here.',
            )
            # The user can send the screenshot directly in this chat; no upload button is needed.
            context.user_data['waiting_child_screenshot'] = True
            text = f'{text}\n\n{manual_text}' if text else manual_text
        if not enabled and currency != 'INR':
            notice = f'⚠️ Automatic checkout is currently unavailable for {currency} in this bot. Use Manual Payment or Telegram Stars.'
            text = f'{text}\n\n{notice}' if text else notice
        if not enabled and (not manual_enabled) and not (stars_enabled and stars_price > 0):
            text = '⚠️ No payment method is currently available. Please contact support.'
        rows.append([InlineKeyboardButton('⬅ Back', callback_data='c_payment_back')])
        kb = InlineKeyboardMarkup(rows)
        if qr_file_id and manual_enabled:
            try:
                await q.message.delete()
            except TelegramError:
                pass
            try:
                if qr_media_type == 'video':
                    payment_page_message = await context.bot.send_video(
                        chat_id=q.message.chat_id, video=qr_file_id, caption=text, reply_markup=kb,
                        **_business_send_kwargs(q),
                    )
                elif qr_media_type in {'image_document', 'video_document'}:
                    payment_page_message = await context.bot.send_document(
                        chat_id=q.message.chat_id, document=qr_file_id, caption=text, reply_markup=kb,
                        **_business_send_kwargs(q),
                    )
                else:
                    payment_page_message = await context.bot.send_photo(
                        chat_id=q.message.chat_id, photo=qr_file_id, caption=text, reply_markup=kb,
                        **_business_send_kwargs(q),
                    )
                if manual_enabled:
                    context.user_data['child_payment_page_chat_id'] = int(payment_page_message.chat_id)
                    context.user_data['child_payment_page_message_id'] = int(payment_page_message.message_id)
            except TelegramError:
                # Keep the callback usable even if an old/invalid QR file_id exists.
                logger.exception('Stored manual payment QR could not be sent; falling back to text')
                payment_page_message = await self.safe_query_message(q, text, kb)
                if manual_enabled and payment_page_message is not None:
                    context.user_data['child_payment_page_chat_id'] = int(payment_page_message.chat_id)
                    context.user_data['child_payment_page_message_id'] = int(payment_page_message.message_id)
        else:
            payment_page_message = await self.safe_query_message(q, text, kb)
            if manual_enabled and payment_page_message is not None:
                context.user_data['child_payment_page_chat_id'] = int(payment_page_message.chat_id)
                context.user_data['child_payment_page_message_id'] = int(payment_page_message.message_id)
            # Persist the exact message containing the Payment Link so the paid
            # webhook can replace this same clone-bot message with the limit
            # notice when capacity is full. Prefer the message returned by the
            # Telegram edit operation, and fall back to the callback message.
            if tracked_gateway_tx_id and gateway_checkout_ready and q.message is not None:
                try:
                    saved_message = payment_page_message or q.message
                    await update_gateway_transaction(
                        tracked_gateway_tx_id,
                        payment_message_chat_id=int(saved_message.chat_id),
                        payment_message_id=int(saved_message.message_id),
                        payment_message_type='text',
                    )
                except Exception:
                    logger.exception(
                        'Could not save payment page message transaction_id=%s',
                        tracked_gateway_tx_id,
                    )
        return True
    if action.startswith('c_star_'):
        context.user_data.pop('waiting_child_screenshot', None)
        plan_id = action.replace('c_star_', '')
        plan = await get_plan(owner, plan_id)
        cfg = await get_gateway_config('seller', owner, decrypt=True)
        stars = int((plan or {}).get('stars_price', 0) or 0)
        if not cfg.get('stars_enabled') or not plan or stars <= 0:
            await q.answer('Telegram Stars is unavailable for this plan.', show_alert=True)
            return True
        seller_account_id = self.seller_account(context)
        limit_status = await seller_subscriber_limit_status(
            seller_account_id, int(q.from_user.id), scope_owner_id=owner,
            group_id=str(plan.get("group_id") or ""),
        )
        if limit_status.get('at_limit') and not limit_status.get('already_active'):
            await save_pending_limit_selection(
                seller_account_id, owner, int(q.from_user.id), str(plan.get('plan_id') or plan_id),
                str(plan.get('name') or 'Plan'),
            )
            await self.notify_subscriber_limit(owner, int(q.from_user.id), plan.get('name'), stars, plan=plan)
            await q.answer()
            await q.message.reply_text(
                '⚠️ Subscriber Limit Reached\n\nThe active subscriber limit has been reached.\nPlease wait for the admin approval.',
                reply_markup=back_keyboard,
            )
            return True
        business_connection_id = getattr(q.message, 'business_connection_id', None)
        if business_connection_id:
            # Business-chat purchases must stay in the connected account chat.
            # A normal send_invoice to q.from_user.id fails when the buyer has
            # never opened /start with this clone bot. Telegram supports Stars
            # invoice links created on behalf of a Business connection.
            payload = f"stars:clone:{owner}:{q.from_user.id}:{plan_id}"
            try:
                invoice_url = await context.bot.create_invoice_link(
                    title=f"{plan['name']} Subscription"[:32],
                    description=f"{plan['duration_text']} access subscription"[:255],
                    payload=payload,
                    currency='XTR',
                    prices=[LabeledPrice(plan['name'][:32], stars)],
                    business_connection_id=str(business_connection_id),
                )
                await context.bot.send_message(
                    chat_id=int(q.message.chat_id),
                    text=(
                        f"⭐ {plan['name']} Subscription\n\n"
                        f"Duration: {plan['duration_text']}\n"
                        f"Price: ⭐ {stars} Stars\n\n"
                        "Tap the button below to complete your payment."
                    ),
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton(f"⭐ Pay {stars} Stars", url=invoice_url)
                    ]]),
                    business_connection_id=str(business_connection_id),
                    disable_web_page_preview=True,
                )
                logger.info(
                    'Business Stars invoice link sent owner=%s user=%s plan=%s chat=%s',
                    owner, q.from_user.id, plan_id, q.message.chat_id,
                )
            except Exception:
                logger.exception(
                    'Business Stars invoice link failed owner=%s user=%s plan=%s connection=%s',
                    owner, q.from_user.id, plan_id, business_connection_id,
                )
                await q.message.reply_text(
                    '⚠️ Telegram Stars payment could not be opened in this chat. Please try again.'
                )
            return True

        # Preserve the original clone-bot invoice flow for normal bot chats.
        await context.bot.send_invoice(
            chat_id=q.from_user.id,
            title=f"{plan['name']} Subscription",
            description=f"{plan['duration_text']} access subscription",
            payload=f"stars:clone:{owner}:{q.from_user.id}:{plan_id}",
            provider_token='',
            currency='XTR',
            prices=[LabeledPrice(plan['name'], stars)],
        )
        return True
    if action.startswith('c_pg_'):
        context.user_data.pop('waiting_child_screenshot', None)
        try:
            _, _, gateway, plan_id = action.split('_', 3)
        except ValueError:
            await q.answer('Invalid payment option', show_alert=True)
            return True
        plan = await get_plan(owner, plan_id)
        if not plan:
            await q.answer('Plan not found', show_alert=True)
            return True
        seller_account_id = self.seller_account(context)
        limit_status = await seller_subscriber_limit_status(seller_account_id, int(q.from_user.id), scope_owner_id=owner, group_id=str(plan.get("group_id") or ""))
        if limit_status.get('at_limit') and not limit_status.get('already_active'):
            await save_pending_limit_selection(seller_account_id, owner, int(q.from_user.id), str(plan.get('plan_id') or plan_id), str(plan.get('name') or 'Plan'))
            await self.notify_subscriber_limit(owner, int(q.from_user.id), plan.get('name'), plan.get('price'), plan=plan)
            await q.answer()
            await q.message.reply_text(
                '⚠️ Subscriber Limit Reached\n\nThe active subscriber limit has been reached.\nPlease wait for the admin approval.',
                reply_markup=back_keyboard,
            )
            return True
        s = await get_seller_settings(owner)
        currency = normalize_currency(s.get('currency')) or 'INR'
        if currency != 'INR':
            await self.safe_query_message(q, f'⚠️ {gateway.title()} automatic checkout is currently configured for INR only. Current bot currency is {currency}. Use Manual Payment or change the currency to INR.', back_keyboard)
            return True
        if gateway == 'instent':
            context.user_data['instent_customer_checkout'] = {'plan_id': str(plan_id), 'owner_id': int(owner)}
            await q.message.reply_text(
                '📧 Instent Payment Details\n\nPlease send your email and 10-digit mobile number in this format:\n\nEMAIL | MOBILE\n\nExample: name@example.com | 9876543210\n\nThese details are required by the payment provider and are used only to create this payment.'
            )
            return True
        if gateway == 'razorpay':
            bot_id = int(context.application.bot_data.get('seller_bot_id') or 0)
            try:
                await cancel_previous_razorpay_qr_for_same_plan(
                    context.bot, owner, q.from_user.id, bot_id, str(plan_id)
                )
            except Exception:
                logger.exception('Could not replace previous Razorpay QR for same plan')
        tx = await create_gateway_transaction(
            scope='seller', owner_id=owner, payer_user_id=q.from_user.id, gateway=gateway,
            amount=float(plan['price']), currency=currency, purpose='child_subscription',
            reference_id=plan_id, metadata={
                'plan_id': plan_id, 'plan_name': plan['name'],
                'customer_name': str(getattr(q.from_user, 'full_name', '') or 'Telegram Customer')[:60],
                'description': f"{plan['name']} subscription",
                'bot_id': int(context.application.bot_data.get('seller_bot_id') or 0),
                'data_owner_id': int(owner),
                'seller_account_id': int(self.seller_account(context)),
                'group_id': str(plan.get('group_id') or ''),
                'target_chat_ids': [int(x) for x in (plan.get('target_chat_ids') or [])],
            },
        )
        try:
            checkout = None
            if gateway == 'razorpay':
                # The pre-created QR pool is only valid in explicit UPI QR mode.
                # In Payment Link mode, always create a Razorpay Payment Link.
                current_gateway_cfg = await get_gateway_config('seller', owner, decrypt=True)
                current_razorpay = ((current_gateway_cfg.get('gateways') or {}).get('razorpay') or {})
                if str(current_razorpay.get('checkout_mode') or 'payment_link').lower() == 'upi_qr':
                    checkout = await _claim_precreated_razorpay_qr(tx, plan, owner, currency)
            if checkout is None:
                checkout = await create_checkout(tx)
            if gateway == 'gram':
                qr_url = str(checkout.get('qr_image_url') or '')
                if not qr_url:
                    raise GatewayError('Gram QR image was not returned')
                remaining = max(0, int(checkout.get('gram_valid_seconds') or 300))
                countdown = f"{remaining // 60:02d}:{remaining % 60:02d}"
                text = (
                    f"💳 UPI PAYMENT\n\nPlan: {plan['name']}\n"
                    f"Amount: {format_currency(currency, float(checkout.get('gram_amount') or plan['price']))}\n"
                    f"Order ID: {checkout.get('gram_order_id') or tx['transaction_id']}\n\n"
                    "📱 Scan QR to Pay\n"
                    "Use any UPI app to scan this QR code.\n\n"
                    f"⏳ Time remaining: {countdown}\n\n"
                    "✅ Automatic Payment Verification\n"
                    "Your plan activates automatically after successful payment."
                )
                try:
                    await q.message.delete()
                except TelegramError:
                    pass
                gram_rows = [[InlineKeyboardButton('⬅ Back', callback_data='c_payment_back')]]
                sent = await context.bot.send_photo(
                    chat_id=q.message.chat_id, photo=qr_url, caption=text,
                    reply_markup=InlineKeyboardMarkup(gram_rows),
                    **_business_send_kwargs(q),
                )
                await update_gateway_transaction(
                    tx['transaction_id'], payment_message_chat_id=int(sent.chat_id),
                    payment_message_id=int(sent.message_id), payment_message_type='photo',
                    gram_screen_created_at=datetime.now(timezone.utc),
                )
                return True
            if gateway == 'razorpay' and checkout.get('checkout_mode') == 'upi_qr':
                image = None
                image_url = str(checkout.get('qr_image_url') or checkout.get('checkout_url') or '')
                cached_file_id = str(checkout.get('telegram_file_id') or '').strip()
                if not cached_file_id:
                    image = _razorpay_qr_photo(checkout)
                    if image is None and not image_url:
                        raise GatewayError('Razorpay QR image was not returned')
                close_by = int(checkout.get('qr_close_by') or 0)
                remaining = max(1, int((close_by - __import__('time').time() + 59) // 60)) if close_by else 30
                text = (
                    f"💳 Razorpay UPI Payment\n\nPlan: {plan['name']}\n"
                    f"Amount: {format_currency(currency, plan['price'])}\n"
                    f"Transaction: {tx['transaction_id']}\n\n"
                    f"📱 Scan this QR with any UPI app.\n"
                    f"⏳ QR is valid for {remaining} minutes.\n"
                    f"✅ Payment will be verified automatically.\n"
                    f"You do not need to send a payment screenshot."
                )
                try:
                    await q.message.delete()
                except TelegramError:
                    pass
                sent = await context.bot.send_photo(
                    chat_id=q.message.chat_id,
                    photo=cached_file_id if cached_file_id else (image if image is not None else image_url),
                    caption=text,
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('⬅ Back', callback_data='c_payment_back')]]),
                    **_business_send_kwargs(q),
                )
                if not cached_file_id and getattr(sent, 'photo', None):
                    try:
                        await cache_razorpay_qr_telegram_file_id(
                            str(checkout.get('qr_code_id') or ''),
                            str(sent.photo[-1].file_id),
                        )
                    except Exception:
                        pass
                await update_gateway_transaction(
                    tx['transaction_id'], payment_message_chat_id=int(sent.chat_id),
                    payment_message_id=int(sent.message_id), payment_message_type='photo',
                )
                return True
            await self.safe_query_message(q, f"💳 {gateway.title()} Secure Payment\n\nPlan: {plan['name']}\nAmount: {format_currency(currency, plan['price'])}\nTransaction: {tx['transaction_id']}\n\nPayment verify hote hi subscription automatically activate hogi.", InlineKeyboardMarkup([[InlineKeyboardButton('💳 Pay Now', url=checkout.get('checkout_url'))], [InlineKeyboardButton('⬅ Back', callback_data='c_payment_back')]]))
            await update_gateway_transaction(
                tx['transaction_id'], payment_message_chat_id=int(q.message.chat_id),
                payment_message_id=int(q.message.message_id), payment_message_type='text',
            )
        except GatewayError as exc:
            await _notify_seller_gateway_failure(
                context.bot, owner, gateway, str(exc), plan, int(q.from_user.id)
            )
            gateway_cfg = await get_gateway_config('seller', owner, decrypt=False)
            configured = dict(gateway_cfg.get('gateways') or {})
            fallback_rows = [
                [InlineKeyboardButton(
                    f"💳 {candidate.title()}",
                    callback_data=f"c_pg_{candidate}_{plan_id}",
                )]
                for candidate in SUPPORTED_GATEWAYS
                if candidate != gateway and bool((configured.get(candidate) or {}).get('enabled'))
            ]
            fallback_rows.append([InlineKeyboardButton('⬅ Back', callback_data='c_payment_back')])
            await self.safe_query_message(
                q, "⚠️ Payment Not Available",
                InlineKeyboardMarkup(fallback_rows),
            )
        return True
        await self.safe_query_message(q, f"💳 {gateway.title()} Secure Payment\n\nPlan: {plan['name']}\nAmount: {format_currency(currency, plan['price'])}\nTransaction: {tx['transaction_id']}\n\nPayment verify hote hi subscription automatically activate hogi.", InlineKeyboardMarkup([[InlineKeyboardButton('💳 Pay Now', url=checkout.get('checkout_url'))], [InlineKeyboardButton('⬅ Back', callback_data='c_payment_back')]]))
        return True
    if action.startswith('c_manual_'):
        plan_id = action.replace('c_manual_', '', 1)
        plan = await get_plan(owner, plan_id)
        if not plan:
            await q.answer('Plan not found', show_alert=True)
            return True
        seller_account_id = self.seller_account(context)
        status = await seller_subscriber_limit_status(seller_account_id, int(q.from_user.id), scope_owner_id=owner, group_id=str(plan.get("group_id") or ""))
        if status.get('at_limit') and not status.get('already_active'):
            await save_pending_limit_selection(seller_account_id, owner, int(q.from_user.id), str(plan_id), str(plan.get('name') or 'Plan'))
            await self.notify_subscriber_limit(owner, int(q.from_user.id), plan.get('name'), plan.get('price'), plan=plan)
            await q.answer()
            await q.message.reply_text(
                '⚠️ Subscriber Limit Reached\n\nThe active subscriber limit has been reached.\nPlease wait for the admin approval.',
                reply_markup=back_keyboard,
            )
            return True
        context.user_data['selected_child_plan'] = plan
        context.user_data['waiting_child_screenshot'] = True
        await q.message.reply_text('📷 Upload your payment screenshot.', reply_markup=back_keyboard)
        return True
    if action == 'c_upload':
        context.user_data['waiting_child_screenshot'] = True
        await q.message.reply_text('📷 Upload your payment screenshot.', reply_markup=back_keyboard)
        return True
    return False
