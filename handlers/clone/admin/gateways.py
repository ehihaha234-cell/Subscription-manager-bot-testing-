"""Feature callback handler extracted from the legacy clone callback router."""

from handlers.common.clone_context import *
import html


async def handle(self, update, context, q, owner, staff, a, role):
    if a == 'a_pg_home':
        cfg = await get_gateway_config('seller', owner, decrypt=True)
        gateways = cfg.get('gateways') or {}
        rz = gateways.get('razorpay') or {}
        cf = gateways.get('cashfree') or {}
        pu = gateways.get('payu') or {}
        gram = gateways.get('gram') or {}
        instent = gateways.get('instent') or {}
        lines = ['🌐 Automatic Payment Gateways', '', f"{('✅' if rz.get('enabled') else '❌')} Razorpay: {('Enabled' if rz.get('enabled') else 'Disabled')} | Credentials: {('Added' if rz.get('key_id') and rz.get('key_secret') else 'Not added')}", f"{('✅' if cf.get('enabled') else '❌')} Cashfree: {('Enabled' if cf.get('enabled') else 'Disabled')} | Credentials: {('Added' if cf.get('client_id') and cf.get('client_secret') else 'Not added')}", f"{('✅' if pu.get('enabled') else '❌')} PayU: {('Enabled' if pu.get('enabled') else 'Disabled')} | Credentials: {('Added' if pu.get('client_id') and pu.get('client_secret') and pu.get('merchant_id') else 'Not added')}", f"{('✅' if gram.get('enabled') else '❌')} Gram UPI: {('Enabled' if gram.get('enabled') else 'Disabled')} | API Key: {('Added' if gram.get('api_key') else 'Not added')}", f"{('✅' if instent.get('enabled') else '❌')} Instent: {('Enabled' if instent.get('enabled') else 'Disabled')} | Credentials: {('Added' if instent.get('merchant_id') and instent.get('merchant_email') and instent.get('api_secret') else 'Not added')}"]
        rows = []
        for gateway in ('razorpay', 'cashfree', 'payu', 'gram', 'instent'):
            g = gateways.get(gateway, {})
            rows.append([InlineKeyboardButton(f"{('✅' if g.get('enabled') else '❌')} {gateway.title()}", callback_data=f'a_pg_view_{gateway}')])
        rows += [[InlineKeyboardButton('📜 Gateway History', callback_data='a_pg_history')], [InlineKeyboardButton('⬅ Back', callback_data='a_payment')]]
        await q.edit_message_text('\n'.join(lines), reply_markup=InlineKeyboardMarkup(rows))
        return True
    if a.startswith('a_pg_view_'):
        gateway = a.replace('a_pg_view_', '')
        cfg = await get_gateway_config('seller', owner, decrypt=True)
        g = (cfg.get('gateways') or {}).get(gateway, {})
        if gateway == 'razorpay':
            await q.edit_message_text(_seller_razorpay_text(g), reply_markup=_seller_razorpay_keyboard(bool(g.get('enabled')), str(g.get('checkout_mode') or 'payment_link')))
            return True
        if gateway == 'gram':
            webhook_active = bool(g.get('webhook_enabled') and g.get('webhook_secret'))
            webhook_url = f"{PUBLIC_BASE_URL.rstrip('/')}/webhooks/gram/seller/{int(owner)}" if PUBLIC_BASE_URL and webhook_active else ""
            url_line = (
                f'Webhook URL: <a href="{html.escape(webhook_url, quote=True)}">{html.escape(webhook_url)}</a>\n'
                if webhook_url else ""
            )
            details = (
                f"API Key: {'Added ✅' if g.get('api_key') else 'Not added ❌'}\n"
                f"Environment: {'TEST / SANDBOX' if str(g.get('api_key') or '').startswith('test_') else 'LIVE'}\n"
                f"Webhook: {'Configured ✅' if webhook_active else 'Optional / Not configured'}\n"
                + url_line
                + ("" if webhook_active else "\n⚠️ Without webhook, more Gram API requests and slight verification delay.")
            )
            rows = [
                [InlineKeyboardButton('⛔ Disable' if g.get('enabled') else '✅ Enable', callback_data='a_pg_toggle_gram')],
                [InlineKeyboardButton('🔑 Set / Replace API Key', callback_data='a_pg_creds_gram')],
                [InlineKeyboardButton('🔗 Set Webhook (Optional)', callback_data='a_pg_gram_webhook')],
            ]
            if webhook_active:
                rows.append([InlineKeyboardButton('🗑 Remove Webhook', callback_data='a_pg_gram_remove_webhook')])
            rows += [
                [InlineKeyboardButton('✅ Test Connection', callback_data='a_pg_testconn_gram')],
                [InlineKeyboardButton('⬅ Back', callback_data='a_pg_home')],
            ]
            await q.edit_message_text(
                f"💳 Gram UPI\n\nStatus: {('Enabled ✅' if g.get('enabled') else 'Disabled ❌')}\n{details}",
                reply_markup=InlineKeyboardMarkup(rows),
                parse_mode='HTML' if webhook_active and webhook_url else None,
                disable_web_page_preview=True,
            )
            return True
        if gateway == 'instent':
            webhook_url = f"{PUBLIC_BASE_URL.rstrip('/')}/webhooks/instent/seller/{int(owner)}" if PUBLIC_BASE_URL else "PUBLIC_BASE_URL is not configured"
            details = (
                f"Merchant ID: {'Added' if g.get('merchant_id') else 'Not added'}\n"
                f"Merchant Email: {'Added' if g.get('merchant_email') else 'Not added'}\n"
                f"API Secret: {'Added' if g.get('api_secret') else 'Not added'}\n"
                f"Environment: LIVE\n"
                f"Payin Callback URL: {webhook_url}\n"
                "Verification: Callback + server-side status API polling"
            )
            await q.edit_message_text(
                f"💳 Instent\n\nStatus: {('Enabled ✅' if g.get('enabled') else 'Disabled ❌')}\n{details}",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton('⛔ Disable' if g.get('enabled') else '✅ Enable', callback_data='a_pg_toggle_instent')],
                    [InlineKeyboardButton('🔑 Set / Replace Credentials', callback_data='a_pg_creds_instent')],
                    [InlineKeyboardButton('✅ Test Connection', callback_data='a_pg_testconn_instent')],
                    [InlineKeyboardButton('⬅ Back', callback_data='a_pg_home')],
                ]),
                disable_web_page_preview=True,
            )
            return True
        if gateway == 'payu':
            details = f"Client ID: {('Added' if g.get('client_id') else 'Not added')}\nClient Secret: {('Added' if g.get('client_secret') else 'Not added')}\nMerchant ID: {('Added' if g.get('merchant_id') else 'Not added')}\nMode: {('TEST / SANDBOX' if str(g.get('mode') or 'live').lower() == 'test' else 'LIVE')}"
            next_mode = 'live' if str(g.get('mode') or 'live').lower() == 'test' else 'test'
            await q.edit_message_text(f"💳 PayU\n\nStatus: {('Enabled ✅' if g.get('enabled') else 'Disabled ❌')}\n{details}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('⛔ Disable' if g.get('enabled') else '✅ Enable', callback_data='a_pg_toggle_payu')], [InlineKeyboardButton('🧪 Switch to ' + ('LIVE' if next_mode == 'live' else 'TEST / SANDBOX'), callback_data='a_pg_mode_payu_' + next_mode)], [InlineKeyboardButton('🔑 Set / Replace Credentials', callback_data='a_pg_creds_payu')], [InlineKeyboardButton('🔎 Validate Settings', callback_data='a_pg_testconn_payu')], [InlineKeyboardButton('⬅ Back', callback_data='a_pg_home')]]))
            return True
        if gateway == 'gram':
            webhook_active = bool(g.get('webhook_enabled') and g.get('webhook_secret'))
            webhook_url = f"{PUBLIC_BASE_URL.rstrip('/')}/webhooks/gram/seller/{int(owner)}" if PUBLIC_BASE_URL and webhook_active else ""
            url_line = (
                f'Webhook URL: <a href="{html.escape(webhook_url, quote=True)}">{html.escape(webhook_url)}</a>\n'
                if webhook_url else ""
            )
            details = (
                f"API Key: {'Added ✅' if g.get('api_key') else 'Not added ❌'}\n"
                f"Environment: {'TEST / SANDBOX' if str(g.get('api_key') or '').startswith('test_') else 'LIVE'}\n"
                f"Webhook: {'Configured ✅' if webhook_active else 'Optional / Not configured'}\n"
                f"Verification: {'Webhook + one-time expiry fallback' if webhook_active else 'API polling: 5–10–20–30–30 sec, then repeat 30 sec'}\n"
                + url_line
                + ("" if webhook_active else "\n⚠️ Without webhook, more Gram API requests and slight verification delay.")
            )
            rows = [
                [InlineKeyboardButton('⛔ Disable' if g.get('enabled') else '✅ Enable', callback_data='a_pg_toggle_gram')],
                [InlineKeyboardButton('🔑 Set / Replace API Key', callback_data='a_pg_creds_gram')],
                [InlineKeyboardButton('🔗 Set Webhook (Optional)', callback_data='a_pg_gram_webhook')],
            ]
            if webhook_active:
                rows.append([InlineKeyboardButton('🗑 Remove Webhook', callback_data='a_pg_gram_remove_webhook')])
            rows += [
                [InlineKeyboardButton('✅ Test Connection', callback_data='a_pg_testconn_gram')],
                [InlineKeyboardButton('⬅ Back', callback_data='a_pg_home')],
            ]
            await q.edit_message_text(
                f"💳 Gram UPI\n\nStatus: {('Enabled ✅' if g.get('enabled') else 'Disabled ❌')}\n{details}",
                reply_markup=InlineKeyboardMarkup(rows),
                parse_mode="HTML" if webhook_active and webhook_url else None,
                disable_web_page_preview=True,
            )
            return True
        if gateway == 'instent':
            webhook_url = f"{PUBLIC_BASE_URL.rstrip('/')}/webhooks/instent/seller/{int(owner)}" if PUBLIC_BASE_URL else "PUBLIC_BASE_URL is not configured"
            details = f"Merchant ID: {'Added' if g.get('merchant_id') else 'Not added'}\nMerchant Email: {'Added' if g.get('merchant_email') else 'Not added'}\nAPI Secret: {'Added' if g.get('api_secret') else 'Not added'}\nEnvironment: LIVE\nPayin Callback URL: {webhook_url}\nVerification: Callback + status API polling"
            await q.edit_message_text(f"💳 Instent\n\nStatus: {('Enabled ✅' if g.get('enabled') else 'Disabled ❌')}\n{details}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('⛔ Disable' if g.get('enabled') else '✅ Enable', callback_data='a_pg_toggle_instent')], [InlineKeyboardButton('🔑 Set / Replace Credentials', callback_data='a_pg_creds_instent')], [InlineKeyboardButton('✅ Test Connection', callback_data='a_pg_testconn_instent')], [InlineKeyboardButton('⬅ Back', callback_data='a_pg_home')]]), disable_web_page_preview=True)
            return True
        details = f"Client ID: {('Added' if g.get('client_id') else 'Not added')}\nClient Secret: {('Added' if g.get('client_secret') else 'Not added')}\nMode: {('TEST / SANDBOX' if str(g.get('mode') or 'live').lower() == 'test' else 'LIVE')}"
        next_mode = 'live' if str(g.get('mode') or 'live').lower() == 'test' else 'test'
        await q.edit_message_text(f"💳 Cashfree\n\nStatus: {('Enabled ✅' if g.get('enabled') else 'Disabled ❌')}\n{details}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('⛔ Disable' if g.get('enabled') else '✅ Enable', callback_data='a_pg_toggle_cashfree')], [InlineKeyboardButton('🧪 Switch to ' + ('LIVE' if next_mode == 'live' else 'TEST / SANDBOX'), callback_data='a_pg_mode_cashfree_' + next_mode)], [InlineKeyboardButton('🔑 Set / Replace Credentials', callback_data='a_pg_creds_cashfree')], [InlineKeyboardButton('✅ Test Connection', callback_data='a_pg_testconn_cashfree')], [InlineKeyboardButton('⬅ Back', callback_data='a_pg_home')]]))
        return True
    if a == 'a_pg_razorpay_mode':
        cfg = await get_gateway_config('seller', owner, decrypt=True)
        g = (cfg.get('gateways') or {}).get('razorpay', {})
        current_mode = str(g.get('checkout_mode') or 'payment_link').lower()
        new_mode = 'payment_link' if current_mode == 'upi_qr' else 'upi_qr'
        try:
            await save_gateway_config('seller', owner, 'razorpay', {'checkout_mode': new_mode})
        except Exception as exc:
            await q.answer(str(exc), show_alert=True)
            return True
        cfg = await get_gateway_config('seller', owner, decrypt=True)
        g = (cfg.get('gateways') or {}).get('razorpay', {})
        await q.edit_message_text(
            _seller_razorpay_text(g),
            reply_markup=_seller_razorpay_keyboard(bool(g.get('enabled')), str(g.get('checkout_mode') or 'payment_link')),
        )
        return True
    if a.startswith('a_pg_mode_') and (a.startswith('a_pg_mode_cashfree_') or a.startswith('a_pg_mode_payu_')):
        gateway = a.split('_')[3]
        mode = a.rsplit('_', 1)[-1].strip().lower()
        if mode not in {'test', 'live'}:
            await q.answer('Invalid mode', show_alert=True)
            return True
        try:
            await save_gateway_config('seller', owner, gateway, {'mode': mode})
        except Exception as exc:
            await q.answer(str(exc), show_alert=True)
            return True
        cfg = await get_gateway_config('seller', owner, decrypt=True)
        g = (cfg.get('gateways') or {}).get(gateway, {})
        if gateway == 'payu':
            details = f"Client ID: {('Added' if g.get('client_id') else 'Not added')}\nClient Secret: {('Added' if g.get('client_secret') else 'Not added')}\nMerchant ID: {('Added' if g.get('merchant_id') else 'Not added')}\nMode: {('TEST / SANDBOX' if mode == 'test' else 'LIVE')}"
            next_mode = 'live' if mode == 'test' else 'test'
            await q.edit_message_text(f"💳 PayU\n\nStatus: {('Enabled ✅' if g.get('enabled') else 'Disabled ❌')}\n{details}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('⛔ Disable' if g.get('enabled') else '✅ Enable', callback_data='a_pg_toggle_payu')], [InlineKeyboardButton('🧪 Switch to ' + ('LIVE' if next_mode == 'live' else 'TEST / SANDBOX'), callback_data='a_pg_mode_payu_' + next_mode)], [InlineKeyboardButton('🔑 Set / Replace Credentials', callback_data='a_pg_creds_payu')], [InlineKeyboardButton('🔎 Validate Settings', callback_data='a_pg_testconn_payu')], [InlineKeyboardButton('⬅ Back', callback_data='a_pg_home')]]))
            return True
        details = f"Client ID: {('Added' if g.get('client_id') else 'Not added')}\nClient Secret: {('Added' if g.get('client_secret') else 'Not added')}\nMode: {('TEST / SANDBOX' if str(g.get('mode') or 'live').lower() == 'test' else 'LIVE')}"
        next_mode = 'live' if mode == 'test' else 'test'
        await q.edit_message_text(f"💳 Cashfree\n\nStatus: {('Enabled ✅' if g.get('enabled') else 'Disabled ❌')}\n{details}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('⛔ Disable' if g.get('enabled') else '✅ Enable', callback_data='a_pg_toggle_cashfree')], [InlineKeyboardButton('🧪 Switch to ' + ('LIVE' if next_mode == 'live' else 'TEST / SANDBOX'), callback_data='a_pg_mode_cashfree_' + next_mode)], [InlineKeyboardButton('🔑 Set / Replace Credentials', callback_data='a_pg_creds_cashfree')], [InlineKeyboardButton('✅ Test Connection', callback_data='a_pg_testconn_cashfree')], [InlineKeyboardButton('⬅ Back', callback_data='a_pg_home')]]))
        return True
    if a.startswith('a_pg_toggle_'):
        gateway = a.replace('a_pg_toggle_', '')
        cfg = await get_gateway_config('seller', owner, decrypt=True)
        g = (cfg.get('gateways') or {}).get(gateway, {})
        try:
            await save_gateway_config('seller', owner, gateway, {'enabled': not bool(g.get('enabled'))})
        except Exception as exc:
            await q.answer(str(exc), show_alert=True)
            return True
        cfg = await get_gateway_config('seller', owner, decrypt=True)
        g = (cfg.get('gateways') or {}).get(gateway, {})
        if gateway == 'razorpay':
            await q.edit_message_text(_seller_razorpay_text(g), reply_markup=_seller_razorpay_keyboard(bool(g.get('enabled')), str(g.get('checkout_mode') or 'payment_link')))
            return True
        if gateway == 'gram':
            webhook_active = bool(g.get('webhook_enabled') and g.get('webhook_secret'))
            webhook_url = f"{PUBLIC_BASE_URL.rstrip('/')}/webhooks/gram/seller/{int(owner)}" if PUBLIC_BASE_URL and webhook_active else ""
            url_line = (
                f'Webhook URL: <a href="{html.escape(webhook_url, quote=True)}">{html.escape(webhook_url)}</a>\n'
                if webhook_url else ""
            )
            details = (
                f"API Key: {'Added ✅' if g.get('api_key') else 'Not added ❌'}\n"
                f"Environment: {'TEST / SANDBOX' if str(g.get('api_key') or '').startswith('test_') else 'LIVE'}\n"
                f"Webhook: {'Configured ✅' if webhook_active else 'Optional / Not configured'}\n"
                + url_line
                + ("" if webhook_active else "\n⚠️ Without webhook, more Gram API requests and slight verification delay.")
            )
            rows = [
                [InlineKeyboardButton('⛔ Disable' if g.get('enabled') else '✅ Enable', callback_data='a_pg_toggle_gram')],
                [InlineKeyboardButton('🔑 Set / Replace API Key', callback_data='a_pg_creds_gram')],
                [InlineKeyboardButton('🔗 Set Webhook (Optional)', callback_data='a_pg_gram_webhook')],
            ]
            if webhook_active:
                rows.append([InlineKeyboardButton('🗑 Remove Webhook', callback_data='a_pg_gram_remove_webhook')])
            rows += [
                [InlineKeyboardButton('✅ Test Connection', callback_data='a_pg_testconn_gram')],
                [InlineKeyboardButton('⬅ Back', callback_data='a_pg_home')],
            ]
            await q.edit_message_text(
                f"💳 Gram UPI\n\nStatus: {('Enabled ✅' if g.get('enabled') else 'Disabled ❌')}\n{details}",
                reply_markup=InlineKeyboardMarkup(rows),
                disable_web_page_preview=True,
            )
            return True
        details = f"Client ID: {('Added' if g.get('client_id') else 'Not added')}\nClient Secret: {('Added' if g.get('client_secret') else 'Not added')}\nMode: {('TEST / SANDBOX' if str(g.get('mode') or 'live').lower() == 'test' else 'LIVE')}"
        next_mode = 'live' if str(g.get('mode') or 'live').lower() == 'test' else 'test'
        await q.edit_message_text(f"💳 Cashfree\n\nStatus: {('Enabled ✅' if g.get('enabled') else 'Disabled ❌')}\n{details}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('⛔ Disable' if g.get('enabled') else '✅ Enable', callback_data='a_pg_toggle_cashfree')], [InlineKeyboardButton('🧪 Switch to ' + ('LIVE' if next_mode == 'live' else 'TEST / SANDBOX'), callback_data='a_pg_mode_cashfree_' + next_mode)], [InlineKeyboardButton('🔑 Set / Replace Credentials', callback_data='a_pg_creds_cashfree')], [InlineKeyboardButton('✅ Test Connection', callback_data='a_pg_testconn_cashfree')], [InlineKeyboardButton('⬅ Back', callback_data='a_pg_home')]]))
        return True
    if a == 'a_pg_webhook_secret':
        context.user_data.clear()
        context.user_data['wait_pg_webhook_secret'] = True
        await q.edit_message_text('🔐 Set Webhook Secret\n\nSend the same Webhook Secret that you created in Razorpay Dashboard.\n\nRazorpay Key Secret and Webhook Secret are different.', reply_markup=self.back('a_pg_view_razorpay'))
        return True
    if a == 'a_pg_webhook_setup':
        try:
            cfg = await get_gateway_config('seller', owner, decrypt=True)
            g = (cfg.get('gateways') or {}).get('razorpay', {})
            await q.edit_message_text(_seller_webhook_setup_text(owner, g), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('🧪 Test Webhook', callback_data='a_pg_test_webhook')], [InlineKeyboardButton('📖 Setup Guide', callback_data='a_pg_webhook_guide')], [InlineKeyboardButton('⬅ Back', callback_data='a_pg_view_razorpay')]]))
        except Exception as exc:
            logger.exception('Seller Razorpay webhook setup page failed for owner=%s', owner)
            await q.answer('Webhook Setup could not open. Please try again.', show_alert=True)
        return True
    if a == 'a_pg_webhook_guide':
        links = await get_official_links()
        rows = []
        if links.get('support'):
            rows.append([InlineKeyboardButton('💬 Contact Support', url=links['support'])])
        rows.append([InlineKeyboardButton('⬅ Back', callback_data='a_pg_webhook_setup')])
        await q.edit_message_text(_seller_webhook_guide_text(), reply_markup=InlineKeyboardMarkup(rows))
        return True
    if a == 'a_pg_test_webhook':
        cfg = await get_gateway_config('seller', owner, decrypt=True)
        g = (cfg.get('gateways') or {}).get('razorpay', {})
        received = g.get('last_webhook_received_at')
        if received:
            when = received.strftime('%Y-%m-%d %H:%M UTC') if isinstance(received, datetime) else str(received)
            text = f'✅ Test Webhook Received\n\nA valid Razorpay webhook signature was received successfully.\nLast received: {when}'
        else:
            text = '🧪 Razorpay Webhook Test\n\nNo valid webhook has been received yet.\n\nSend a test webhook from Razorpay Dashboard or complete a test payment, then tap Check Again.'
        await q.edit_message_text(text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('🔄 Check Again', callback_data='a_pg_test_webhook')], [InlineKeyboardButton('📖 Setup Guide', callback_data='a_pg_webhook_guide')], [InlineKeyboardButton('⬅ Back', callback_data='a_pg_webhook_setup')]]))
        return True
    if a == 'a_pg_gram_webhook':
        context.user_data.clear()
        context.user_data['wait_pg_gram_webhook_secret'] = True
        await q.edit_message_text(
            '🔗 Set Gram Webhook (Optional)\n\nSend the Webhook Secret configured in your Gram gateway dashboard.\nThe same secret is stored securely and used to authenticate webhook requests.',
            reply_markup=self.back('a_pg_view_gram'),
        )
        return True
    if a == 'a_pg_gram_remove_webhook':
        await save_gateway_config('seller', owner, 'gram', {
            'webhook_secret': '',
            'webhook_enabled': False,
        })
        cfg = await get_gateway_config('seller', owner, decrypt=True)
        g = (cfg.get('gateways') or {}).get('gram', {})
        details = (
            f"API Key: {'Added ✅' if g.get('api_key') else 'Not added ❌'}\n"
            f"Environment: {'TEST / SANDBOX' if str(g.get('api_key') or '').startswith('test_') else 'LIVE'}\n"
            "Webhook: Optional / Not configured\n"
            "⚠️ Without webhook, more Gram API requests and slight verification delay."
        )
        await q.edit_message_text(
            f"💳 Gram UPI\n\nStatus: {('Enabled ✅' if g.get('enabled') else 'Disabled ❌')}\n{details}",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton('⛔ Disable' if g.get('enabled') else '✅ Enable', callback_data='a_pg_toggle_gram')],
                [InlineKeyboardButton('🔑 Set / Replace API Key', callback_data='a_pg_creds_gram')],
                [InlineKeyboardButton('🔗 Set Webhook (Optional)', callback_data='a_pg_gram_webhook')],
                [InlineKeyboardButton('✅ Test Connection', callback_data='a_pg_testconn_gram')],
                [InlineKeyboardButton('⬅ Back', callback_data='a_pg_home')],
            ]),
        )
        return True
    if a.startswith('a_pg_testconn_'):
        gateway = a.replace('a_pg_testconn_', '')
        try:
            await test_gateway_connection('seller', owner, gateway)
            await q.edit_message_text(f'✅ {gateway.title()} connection successful.\n\n' + ('PayU OAuth credentials and Payment Links API access verified.' if gateway == 'payu' else 'API access verified.'), reply_markup=self.back(f'a_pg_view_{gateway}'))
        except GatewayError as exc:
            await q.edit_message_text(f'❌ {gateway.title()} connection failed.\n\n{exc}', reply_markup=self.back(f'a_pg_view_{gateway}'))
        return True
    if a.startswith('a_pg_creds_'):
        gateway = a.replace('a_pg_creds_', '')
        context.user_data.clear()
        context.user_data['wait_pg_credentials'] = gateway
        help_text = {'razorpay': 'KEY_ID | KEY_SECRET', 'cashfree': 'CLIENT_ID | CLIENT_SECRET', 'payu': 'CLIENT_ID | CLIENT_SECRET | MERCHANT_ID', 'gram': 'Gram UPI API Key', 'instent': 'MERCHANT_ID | MERCHANT_EMAIL | API_SECRET'}[gateway]
        await q.edit_message_text(f'Send credentials in one message:\n{help_text}', reply_markup=self.back(f'a_pg_view_{gateway}'))
        return True
    if a == 'a_pg_history':
        items = await gateway_history('seller', owner, 25)
        settings = await get_seller_settings(owner)
        currency = settings.get('currency')
        text = '📜 Gateway History\n\n' + '\n'.join((f"• {x.get('gateway', '-').title()} {format_currency(currency, x.get('amount', 0))} — {x.get('status')}" for x in items))
        await q.edit_message_text(text if items else '📜 No gateway payments yet.', reply_markup=self.back('a_pg_home'))
        return True
    return False
