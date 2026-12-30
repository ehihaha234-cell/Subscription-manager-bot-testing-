"""Feature callback handler extracted from the legacy clone callback router."""

from handlers.common.clone_context import *


async def _clone_qr_file_id(context, owner: int) -> str:
    bot_id = int(context.application.bot_data.get("seller_bot_id") or 0)
    qr = await get_bot_payment_qr(bot_id) if bot_id else ""
    if qr:
        return qr
    # Backward compatibility for the original clone whose QR lived only in
    # seller_settings.
    settings = await get_seller_settings(owner)
    return str(settings.get("upi_qr_file_id") or "")

async def _update_payment_notification_messages(context, owner, payment_id, caption, current_message=None):
    """Edit every pending-payment notification for this payment."""
    refs = list(await get_payment_notification_messages(owner, payment_id) or [])
    # Always include the message whose Approve/Reject button was pressed. This
    # also repairs legacy payments whose reference was not stored.
    if current_message is not None:
        try:
            refs.append({
                "chat_id": int(current_message.chat_id),
                "message_id": int(current_message.message_id),
            })
        except (TypeError, ValueError, AttributeError):
            pass

    seen = set()
    updated = 0
    for ref in refs:
        try:
            chat_id = int(ref.get("chat_id"))
            message_id = int(ref.get("message_id"))
        except (TypeError, ValueError, AttributeError):
            continue
        key = (chat_id, message_id)
        if key in seen:
            continue
        seen.add(key)
        try:
            await context.bot.edit_message_caption(
                chat_id=chat_id,
                message_id=message_id,
                caption=caption,
                reply_markup=None,
            )
            updated += 1
        except TelegramError as exc:
            # Legacy/text notifications are handled as a fallback.
            try:
                await context.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=caption,
                    reply_markup=None,
                )
                updated += 1
                continue
            except TelegramError:
                logger.warning(
                    "Could not update payment notification owner=%s payment=%s chat=%s message=%s: %s",
                    owner, payment_id, chat_id, message_id, exc,
                )
    logger.info(
        "Payment notification status update owner=%s payment=%s updated=%s total_refs=%s",
        owner, payment_id, updated, len(seen),
    )
    return updated


async def handle(self, update, context, q, owner, staff, a, role):
    if a == 'a_payment':
        settings = await get_seller_settings(owner)
        qr_file_id = await _clone_qr_file_id(context, owner)
        gateway_cfg = await get_gateway_config('seller', owner, decrypt=True)
        gateways = gateway_cfg.get('gateways') or {}
        rz = gateways.get('razorpay') or {}
        cf = gateways.get('cashfree') or {}
        pu = gateways.get('payu') or {}
        gram = gateways.get('gram') or {}
        instent = gateways.get('instent') or {}
        manual_enabled = bool(gateway_cfg.get('manual_enabled', True))
        stars_enabled = bool(gateway_cfg.get('stars_enabled', False))
        await q.edit_message_text(f"💳 Payment Settings\n\n{('✅' if rz.get('enabled') else '❌')} Razorpay: {('Enabled' if rz.get('enabled') else 'Disabled')} | Credentials: {('Added' if rz.get('key_id') and rz.get('key_secret') else 'Not added')}\n{('✅' if cf.get('enabled') else '❌')} Cashfree: {('Enabled' if cf.get('enabled') else 'Disabled')} | Credentials: {('Added' if cf.get('client_id') and cf.get('client_secret') else 'Not added')}\n{('✅' if pu.get('enabled') else '❌')} PayU: {'Enabled' if pu.get('enabled') else 'Disabled'} | Credentials: {'Added' if pu.get('client_id') and pu.get('client_secret') and pu.get('merchant_id') else 'Not added'}\n{('✅' if gram.get('enabled') else '❌')} Gram UPI: {'Enabled' if gram.get('enabled') else 'Disabled'} | Credentials: {'Added' if gram.get('api_key') else 'Not added'}\n{('✅' if instent.get('enabled') else '❌')} Instent: {'Enabled' if instent.get('enabled') else 'Disabled'} | Credentials: {'Added' if instent.get('merchant_id') and instent.get('merchant_email') and instent.get('api_secret') else 'Not added'}\n{('✅' if manual_enabled else '❌')} Manual Payment: {('Enabled' if manual_enabled else 'Disabled')}\n{('✅' if stars_enabled else '❌')} Telegram Stars: {('Enabled' if stars_enabled else 'Disabled')}\n\nUPI ID: {settings.get('upi_id') or 'Not added'}\nUPI Name: {settings.get('upi_name') or 'Not added'}\nQR Code: {('Added ✅' if qr_file_id else 'Not added ❌')}", reply_markup=self.payment_menu())
        return True
    if a == 'a_stars_toggle':
        gateway_cfg = await get_gateway_config('seller', owner, decrypt=True)
        await set_gateway_preferences(
            'seller', owner,
            stars_enabled=not bool(gateway_cfg.get('stars_enabled', False)),
        )
        settings = await get_seller_settings(owner)
        qr_file_id = await _clone_qr_file_id(context, owner)
        gateway_cfg = await get_gateway_config('seller', owner, decrypt=True)
        gateways = gateway_cfg.get('gateways') or {}
        rz = gateways.get('razorpay') or {}
        cf = gateways.get('cashfree') or {}
        pu = gateways.get('payu') or {}
        gram = gateways.get('gram') or {}
        instent = gateways.get('instent') or {}
        manual_enabled = bool(gateway_cfg.get('manual_enabled', True))
        stars_enabled = bool(gateway_cfg.get('stars_enabled', False))
        await q.edit_message_text(
            f"💳 Payment Settings\n\n"
            f"{('✅' if rz.get('enabled') else '❌')} Razorpay: {('Enabled' if rz.get('enabled') else 'Disabled')} | Credentials: {('Added' if rz.get('key_id') and rz.get('key_secret') else 'Not added')}\n"
            f"{('✅' if cf.get('enabled') else '❌')} Cashfree: {('Enabled' if cf.get('enabled') else 'Disabled')} | Credentials: {('Added' if cf.get('client_id') and cf.get('client_secret') else 'Not added')}\n"
            f"{('✅' if pu.get('enabled') else '❌')} PayU: {('Enabled' if pu.get('enabled') else 'Disabled')} | Credentials: {('Added' if pu.get('client_id') and pu.get('client_secret') and pu.get('merchant_id') else 'Not added')}\n"
            f"{('✅' if gram.get('enabled') else '❌')} Gram UPI: {('Enabled' if gram.get('enabled') else 'Disabled')} | Credentials: {('Added' if gram.get('api_key') else 'Not added')}\n"
            f"{('✅' if instent.get('enabled') else '❌')} Instent: {('Enabled' if instent.get('enabled') else 'Disabled')} | Credentials: {('Added' if instent.get('merchant_id') and instent.get('merchant_email') and instent.get('api_secret') else 'Not added')}\n"
            f"{('✅' if manual_enabled else '❌')} Manual Payment: {('Enabled' if manual_enabled else 'Disabled')}\n"
            f"{('✅' if stars_enabled else '❌')} Telegram Stars: {('Enabled' if stars_enabled else 'Disabled')}\n\n"
            f"UPI ID: {settings.get('upi_id') or 'Not added'}\n"
            f"UPI Name: {settings.get('upi_name') or 'Not added'}\n"
            f"QR Code: {('Added ✅' if qr_file_id else 'Not added ❌')}",
            reply_markup=self.payment_menu(),
        )
        return True
    if a == 'a_manual_payment':
        settings = await get_seller_settings(owner)
        qr_file_id = await _clone_qr_file_id(context, owner)
        gateway_cfg = await get_gateway_config('seller', owner, decrypt=True)
        manual_enabled = bool(gateway_cfg.get('manual_enabled', True))
        await q.edit_message_text(f"💵 Manual Payment\n\nUPI ID: {settings.get('upi_id') or 'Not added'}\nUPI Name: {settings.get('upi_name') or 'Not added'}\nQR Code: {('Added ✅' if qr_file_id else 'Not added ❌')}", reply_markup=self.manual_payment_menu(manual_enabled))
        return True
    if a == 'a_manual_toggle':
        gateway_cfg = await get_gateway_config('seller', owner, decrypt=True)
        await set_gateway_preferences('seller', owner, manual_enabled=not gateway_cfg.get('manual_enabled', True))
        settings = await get_seller_settings(owner)
        qr_file_id = await _clone_qr_file_id(context, owner)
        gateway_cfg = await get_gateway_config('seller', owner, decrypt=True)
        manual_enabled = bool(gateway_cfg.get('manual_enabled', True))
        await q.edit_message_text(f"💵 Manual Payment\n\nUPI ID: {settings.get('upi_id') or 'Not added'}\nUPI Name: {settings.get('upi_name') or 'Not added'}\nQR Code: {('Added ✅' if qr_file_id else 'Not added ❌')}", reply_markup=self.manual_payment_menu(manual_enabled))
        return True
    if a == 'a_remove_qr':
        bot_id = int(context.application.bot_data.get("seller_bot_id") or 0)
        clone_record = await get_bot_by_bot_id(bot_id) if bot_id else None
        if bot_id:
            await set_bot_payment_qr(bot_id, "")
        # Do not clear another clone's legacy QR. Only the original clone whose
        # database scope is the seller account owns the old shared setting.
        if clone_record and int(clone_record.get('data_owner_id') or 0) == int(owner):
            await set_seller_setting(owner, 'upi_qr_file_id', '')
        settings = await get_seller_settings(owner)
        gateway_cfg = await get_gateway_config('seller', owner, decrypt=True)
        manual_enabled = bool(gateway_cfg.get('manual_enabled', True))
        await q.edit_message_text(f"💵 Manual Payment\n\nUPI ID: {settings.get('upi_id') or 'Not added'}\nUPI Name: {settings.get('upi_name') or 'Not added'}\nQR Code: Not added ❌", reply_markup=self.manual_payment_menu(manual_enabled))
        return True
    if a == 'a_payment_preview':
        settings = await get_seller_settings(owner)
        qr_file_id = await _clone_qr_file_id(context, owner)
        preview = f"💳 Payment Details\n\nUPI ID: {settings.get('upi_id') or 'Not Set'}\nUPI Name: {settings.get('upi_name') or 'Not Set'}\nQR Code: {('Added' if qr_file_id else 'Not Added')}"
        preview_kb = self.back('a_manual_payment')
        if qr_file_id:
            await q.message.reply_photo(qr_file_id, caption=preview, reply_markup=preview_kb)
        else:
            await q.edit_message_text(preview, reply_markup=preview_kb)
        return True
    state = {'a_set_upi_id': ('wait_upi_id', 'Send UPI ID', 'a_manual_payment'), 'a_set_upi_name': ('wait_upi_name', 'Send UPI Name', 'a_manual_payment'), 'a_set_bot_name': ('wait_bot_name', 'Send Bot Name', 'a_settings'), 'a_set_support': ('wait_support', 'Send Support Username', 'a_settings'), 'a_set_currency': ('wait_currency', 'Send Currency', 'a_settings'), 'a_set_timezone': ('wait_timezone', '__TIMEZONE_PICKER__', 'a_settings'), 'a_set_reminder': ('wait_reminder', 'Send Reminder Days', 'a_settings'), 'a_set_referral_days': ('wait_referral_days', 'Send free reward days per successful referral', 'a_settings')}
    if a in state:
        key, msg, back = state[a]
        context.user_data.clear()
        if a == 'a_set_timezone':
            settings = await get_seller_settings(owner)
            await q.edit_message_text(timezone_guide(settings.get('timezone') or 'Asia/Kolkata'), reply_markup=timezone_keyboard('a_tz_', 'a_settings'))
        else:
            context.user_data[key] = True
            await q.edit_message_text(msg, reply_markup=self.back(back))
        return True
    if a == 'a_set_qr':
        context.user_data.clear()
        context.user_data['wait_qr'] = True
        await q.edit_message_text('Send QR image', reply_markup=self.back('a_manual_payment'))
        return True
    if a == 'a_settings':
        s = await get_seller_settings(owner)
        # Prefetch Welcome Message settings so its callbacks can render immediately.
        context.chat_data['_welcome_settings_cache'] = dict(s)
        await q.edit_message_text(f"⚙ Bot Settings\n\nBot Name: {s.get('bot_name')}\nSupport: {s.get('support_username') or 'Not Set'}\nCurrency: {s.get('currency')}\nTimezone: {s.get('timezone')}\nReminder: {s.get('reminder_days')}", reply_markup=self.settings_menu())
        return True
    if a == 'a_pending':
        ps = await pending_payments(owner)
        lines = ['📨 Pending Payments\n']
        kb = []
        for p in ps:
            lines.append(f"• {p['user_id']} | ₹{p['amount']:g} | {p['plan']}")
            kb.append([InlineKeyboardButton(f"View {p['user_id']}", callback_data=f"a_pay_view_{p['payment_id']}")])
        kb.append([InlineKeyboardButton('⬅ Back', callback_data='a_home')])
        await q.edit_message_text('\n'.join(lines) if ps else '📨 No pending payments', reply_markup=InlineKeyboardMarkup(kb))
        return True
    if a.startswith('a_pay_view_'):
        p = await get_payment(owner, a.replace('a_pay_view_', ''))
        if not p:
            await q.edit_message_text('Not found', reply_markup=self.admin_menu())
            return True
        kb = InlineKeyboardMarkup([[InlineKeyboardButton('✅ Approve', callback_data=f"a_pay_ok_{p['payment_id']}"), InlineKeyboardButton('❌ Reject', callback_data=f"a_pay_no_{p['payment_id']}")], [InlineKeyboardButton('⬅ Back', callback_data='a_pending')]])
        caption = await self.payment_details_caption(owner, p, status=p.get('status', 'pending'))
        await q.message.reply_photo(p['screenshot_file_id'], caption=caption, reply_markup=kb)
        return True
    if a.startswith('a_pay_ok_') or a.startswith('a_pay_no_'):
        approve = a.startswith('a_pay_ok_')
        pid = a.replace('a_pay_ok_' if approve else 'a_pay_no_', '', 1)
        p = await get_payment(owner, pid)
        if not p:
            await q.answer('Payment not found', show_alert=True)
            return True
        current_status = p.get('status', 'pending')
        if current_status in {'approved', 'rejected'}:
            final_caption = await self.payment_details_caption(owner, p, status=current_status, processed_by=p.get('admin_id'))
            try:
                await q.edit_message_caption(caption=final_caption, reply_markup=None)
            except BadRequest:
                pass
            await q.answer(f'Already {current_status}', show_alert=True)
            return True
        if not approve:
            changed = await set_payment_status(owner, pid, 'rejected', owner)
            if not changed:
                await q.answer('Payment is already being processed', show_alert=True)
                return True
            await context.bot.send_message(p['user_id'], '❌ Payment rejected')
            rejected_caption = await self.payment_details_caption(owner, p, status='rejected', processed_by=owner)
            await _update_payment_notification_messages(
                context, owner, p.get('payment_id'), rejected_caption, current_message=q.message
            )
            return True
        claimed = await claim_payment_for_processing(owner, pid, owner)
        if not claimed:
            latest = await get_payment(owner, pid)
            latest_status = (latest or {}).get('status', 'unknown')
            await q.answer(f'Payment status: {latest_status}', show_alert=True)
            return True
        try:
            seller_account_id = self.seller_account(context)
            limit_status = await seller_subscriber_limit_status(seller_account_id, int(p['user_id']), scope_owner_id=owner, group_id=str(p.get("group_id") or ""))
            if limit_status.get('at_limit') and not limit_status.get('already_active'):
                # Keep this manual payment pending. The seller can upgrade the
                # plan and press Approve again once capacity is available.
                await release_processing_payment(owner, pid, 'seller subscriber limit reached')
                await q.answer()
                main_username = str(MAIN_BOT_USERNAME or '').lstrip('@').strip()
                buy_url = (
                    f'https://t.me/{main_username}?start=sellerplan'
                    if main_username else 'https://t.me/'
                )
                warning_keyboard = InlineKeyboardMarkup([
                    [InlineKeyboardButton('💎 Buy/Change Plan', url=buy_url)],
                    [InlineKeyboardButton('👤 Profile', callback_data='a_seller_profile')],
                ])
                count = int(limit_status.get('count', 0))
                limit = int(limit_status.get('limit', 0))
                warning_text = (
                    '⚠️ Plan Usage Warning\n\n'
                    f'👥 Active Subscribers: {count}/{limit}\n\n'
                    'According to your plan\n'
                    'Your subscriber limit is full\n'
                    'Please upgrade your plan.'
                )
                try:
                    await context.bot.send_message(
                        chat_id=seller_account_id,
                        text=warning_text,
                        reply_markup=warning_keyboard,
                    )
                except Exception:
                    logger.exception(
                        'Could not send plan usage warning seller=%s payment=%s',
                        seller_account_id, pid,
                    )
                return True
            group_id = str(p.get('group_id') or '').strip()
            target_ids = set()
            try:
                target_ids = {int(x) for x in (p.get('target_chat_ids') or [])}
            except (TypeError, ValueError):
                target_ids = set()
            if group_id and not target_ids:
                target_group = await get_plan_group(owner, group_id)
                target_ids = {int(x) for x in ((target_group or {}).get('chat_ids') or [])}

            now = datetime.now(timezone.utc)
            if group_id:
                previous_sub = await get_plan_group_subscription(owner, p['user_id'], group_id)
                previous_expiry = (previous_sub or {}).get('expiry_date')
                if previous_expiry and previous_expiry.tzinfo is None:
                    previous_expiry = previous_expiry.replace(tzinfo=timezone.utc)
                was_already_active = bool(previous_sub and previous_sub.get('active') and previous_expiry and previous_expiry > now)
                manual_fulfillment = await fulfill_plan_group_subscription(
                    owner, p['user_id'], f'manual:{owner}:{pid}', group_id,
                    p['plan'], p['duration_minutes'], amount=p.get('amount'),
                    duration_text=p.get('duration_text'), target_chat_ids=target_ids,
                )
            else:
                previous_sub = await get_subscription(owner, p['user_id'])
                previous_expiry = (previous_sub or {}).get('expiry_date')
                if previous_expiry and previous_expiry.tzinfo is None:
                    previous_expiry = previous_expiry.replace(tzinfo=timezone.utc)
                was_already_active = bool(previous_sub and previous_sub.get('active') and previous_expiry and previous_expiry > now)
                manual_fulfillment = await fulfill_subscription_payment(
                    owner, p['user_id'], f'manual:{owner}:{pid}', p['plan'], p['duration_minutes'],
                    amount=p.get('amount'), duration_text=p.get('duration_text')
                )
            expiry = manual_fulfillment.get('expiry_date')
            await record_payment_subscription_snapshot(
                owner, pid,
                (manual_fulfillment.get('subscription') or {}).get('start_date') or now,
                expiry,
            )
            referral = await mark_referral_rewarded(owner, p['user_id'], payment_id=pid)
            if referral:
                settings = await get_seller_settings(owner)
                reward_days = int(settings.get('referral_reward_days', 7) or 0)
                referrer_id = int(referral['referrer_user_id'])
                try:
                    if reward_days > 0:
                        await activate_subscription(owner, referrer_id, 'Referral Reward', reward_days * 1440, amount=0, duration_text=f'{reward_days}d')
                    finalized_reward = await finalize_referral_reward(owner, p['user_id'], payment_id=pid)
                    if not finalized_reward:
                        raise RuntimeError('Referral reward finalization was not applied')
                    if reward_days > 0:
                        try:
                            await context.bot.send_message(referrer_id, f'🎉 Referral Reward Added!\nYou received {reward_days} free day(s).')
                        except Exception:
                            logger.exception('Referral reward notification failed owner=%s referrer=%s payment=%s', owner, referrer_id, pid)
                except Exception as exc:
                    await release_referral_reward(owner, p['user_id'], str(exc), payment_id=pid)
                    logger.exception('Referral reward processing failed owner=%s referred=%s payment=%s', owner, p['user_id'], pid)
            links = []
            channels_for_payment = await get_channels(owner)
            if target_ids:
                channels_for_payment = [ch for ch in channels_for_payment if int(ch.get("chat_id", 0)) in target_ids]
            # Normalize the exact subscription expiry once; Telegram requires a future datetime.
            invite_expiry = expiry
            if isinstance(invite_expiry, str):
                invite_expiry = datetime.fromisoformat(invite_expiry.replace("Z", "+00:00"))
            if isinstance(invite_expiry, datetime):
                if invite_expiry.tzinfo is None:
                    # Subscription timestamps stored as naive values are UTC in this codebase.
                    invite_expiry = invite_expiry.replace(tzinfo=timezone.utc)
                else:
                    invite_expiry = invite_expiry.astimezone(timezone.utc)
            else:
                invite_expiry = None

            for ch in channels_for_payment:
                inv = None
                try:
                    if not invite_expiry or invite_expiry <= datetime.now(timezone.utc):
                        raise ValueError("Subscription expiry is missing or already expired")
                    inv = await context.bot.create_chat_invite_link(
                        chat_id=int(ch['chat_id']),
                        member_limit=1,
                        expire_date=invite_expiry,
                        name=f"Subscription access {p['user_id']}",
                    )
                    if not getattr(inv, "expire_date", None):
                        raise ValueError("Telegram did not return a time-limited invite")
                    # Save only the timed lifecycle record. The legacy save_invite()
                    # has no expiry field and can cause an independent revoke path.
                    from database.subscription_invites import record_subscription_invite
                    await record_subscription_invite(
                        owner, p['user_id'], ch['chat_id'], inv.invite_link, invite_expiry,
                        group_id=str(group_id) if group_id else None,
                    )
                    links.append(f"{ch.get('title')}: {inv.invite_link}")
                except Exception as exc:
                    # Do not silently leave a partially-created, untracked link active.
                    if inv is not None:
                        try:
                            await context.bot.revoke_chat_invite_link(
                                chat_id=int(ch['chat_id']), invite_link=inv.invite_link
                            )
                        except Exception:
                            logger.exception(
                                "Could not revoke untracked manual-payment invite owner=%s user=%s chat=%s link_suffix=%s",
                                owner, p.get('user_id'), ch.get('chat_id'), str(inv.invite_link)[-12:],
                            )
                    logger.exception(
                        "Timed manual-payment invite failed owner=%s user=%s chat=%s expiry=%s error=%s",
                        owner, p.get('user_id'), ch.get('chat_id'), invite_expiry, exc,
                    )
                    links.append(f"{ch.get('title')}: invite failed ({exc})")
            finalized = await finalize_processed_payment(owner, pid, 'approved', owner)
            if not finalized:
                raise RuntimeError('Could not finalize payment status')
            expiry_text = self.format_dt(expiry)
            invoice = await create_invoice(owner, p['user_id'], p, (await get_seller_settings(owner)).get('bot_name', 'Seller'))
            await audit('child_payment_approved', owner, owner, {'payment_id': pid, 'invoice_no': invoice['invoice_no']})
            if was_already_active:
                status_text = f'ℹ️ Your subscription was already active.\nYour new payment has been added to your existing subscription.\n\n📅 Previous Expiry: {self.format_dt(previous_expiry)}\n📅 New Expiry: {expiry_text}\n\n🔗 A fresh private invite link has been generated for you.'
            else:
                status_text = f'📅 Expiry Date: {expiry_text}\n\n🔗 Your fresh private invite link has been generated.'
            target_lines = ''
            if group_id:
                target_names = [
                    str(ch.get('title') or ch.get('chat_id') or 'Group/Channel')
                    for ch in channels_for_payment
                    if int(ch.get('chat_id', 0)) in target_ids
                ]
                target_lines = (
                    '🎯 Target Group/Channel:\n' + '\n'.join(f'• {name}' for name in target_names) + '\n\n'
                    if target_names else f'🎯 Target Group/Channel: {group_id}\n\n'
                )
            approval_text = (f"✅ Payment approved manually\n━━━━━━━━━━━━━━━━━━━━━━\n📦 Purchased Plan: {p['plan']}\n💰 Amount: ₹{float(p.get('amount') or 0):g}\n🧾 Payment ID: {pid}\n⌛ Added Duration: {p.get('duration_text') or '-'}\n🧾 Receipt/Invoice: {invoice['invoice_no']}\n━━━━━━━━━━━━━━━━━━━━━━\n\n{target_lines}{status_text}\n\nJoin using your private invite link(s):\n\n" + '\n\n'.join(links))
            await context.bot.send_message(p['user_id'], approval_text, disable_web_page_preview=True)
            from handlers.clone.business_notifications import send_business_notification
            await send_business_notification(context.bot, owner, int(p['user_id']), approval_text)
            approved_caption = await self.payment_details_caption(owner, p, status='approved', processed_by=owner)
            await _update_payment_notification_messages(
                context, owner, p.get('payment_id'), approved_caption, current_message=q.message
            )
        except Exception as exc:
            logger.exception('Payment approval failed owner=%s payment=%s', owner, pid)
            await release_processing_payment(owner, pid, str(exc))
            await q.answer('Approval failed. Payment is still pending; you can press Approve again.', show_alert=True)
            try:
                await q.edit_message_caption(caption=await self.payment_details_caption(owner, p, status='pending') + '\n\n⚠️ Last approval attempt failed. Payment was kept pending safely.', reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('✅ Approve', callback_data=f'a_pay_ok_{pid}'), InlineKeyboardButton('❌ Reject', callback_data=f'a_pay_no_{pid}')]]))
            except Exception:
                pass
        return True
    if a == 'a_history' or a.startswith('a_history_'):
        from database.seller_data import payment_history_daily_pages
        try:
            page_index = max(0, int(a.rsplit('_', 1)[1])) if a.startswith('a_history_') else 0
        except (TypeError, ValueError):
            page_index = 0

        days = await payment_history_daily_pages(owner)
        if not days:
            await q.edit_message_text('📜 Payment History\n\nNo transactions found.', reply_markup=self.back())
            return True

        page_index = min(page_index, len(days) - 1)
        _, day_payments = days[page_index]
        date_label = day_payments[0].get('_history_local_date') or 'Date unavailable'
        total_amount = sum(float(p.get('amount') or 0) for p in day_payments)
        lines = ['📜 Payment History', '', f'📅 {date_label}  ({len(day_payments)} Transactions)', '']

        method_labels = {
            'manual': 'Manual', 'razorpay': 'Razorpay', 'cashfree': 'Cashfree',
            'stars': 'Telegram Stars', 'telegram_stars': 'Telegram Stars',
            'telegram-stars': 'Telegram Stars',
        }
        for index, payment in enumerate(day_payments, 1):
            user_id = payment.get('user_id', 'Unknown')
            user_data = await get_user(owner, int(user_id)) if str(user_id).isdigit() else None
            username = payment.get('username') or (user_data or {}).get('username')
            username_text = '@' + str(username).lstrip('@') if username else 'No Username'
            amount = float(payment.get('amount') or 0)
            validity = payment.get('duration_text') or payment.get('plan') or 'Unknown'
            method_raw = str(payment.get('payment_method') or ('manual' if payment.get('screenshot_file_id') else 'unknown')).lower()
            method = method_labels.get(method_raw, method_raw.replace('_', ' ').title())
            time_text = payment.get('_history_local_time') or 'Time unavailable'
            status_icon = '✅' if payment.get('status') == 'approved' else '❌'
            lines.extend([
                f'{status_icon} {index}. {username_text}',
                f'🆔 ID: {user_id}  |  💰 ₹{amount:g}',
                f'⏳ {validity}  |  💳 {method}  |  🕒 {time_text}',
                '',
            ])

        lines.extend([
            f'🪙 Total: ₹{total_amount:g}  |  Transactions: {len(day_payments)}',
            f'📄 Page: {page_index + 1} / {len(days)}',
        ])
        nav = []
        if page_index > 0:
            nav.append(InlineKeyboardButton('⬅️ Previous', callback_data=f'a_history_{page_index - 1}'))
        if page_index < len(days) - 1:
            nav.append(InlineKeyboardButton('➡️ Next', callback_data=f'a_history_{page_index + 1}'))
        keyboard = [nav] if nav else []
        keyboard.append([InlineKeyboardButton('⬅️ Back', callback_data='a_home')])
        await q.edit_message_text('\n'.join(lines), reply_markup=InlineKeyboardMarkup(keyboard))
        return True
    return False
