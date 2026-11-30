"""Plan Group based User Management callbacks."""

from handlers.common.clone_context import *
from uuid import uuid4
from datetime import datetime, timezone
from zoneinfo import ZoneInfo


def _duration_minutes(value: str):
    value = str(value or "").strip().lower()
    if value.endswith("mo"):
        amount = int(value[:-2]); return amount * 30 * 1440
    if value.endswith("y"):
        amount = int(value[:-1]); return amount * 365 * 1440
    if value.endswith("m"):
        amount = int(value[:-1]); return amount
    if value.endswith("h"):
        amount = int(value[:-1]); return amount * 60
    if value.endswith("d"):
        amount = int(value[:-1]); return amount * 1440
    raise ValueError


async def _group_label(owner, sub):
    group = await get_plan_group(owner, str(sub.get("group_id") or ""))
    if group:
        targets = group.get("targets") or []
        names = [str(x.get("title") or x.get("chat_id")) for x in targets]
        if names:
            return ", ".join(names)
    targets = sub.get("target_chat_ids") or []
    return ", ".join(str(x) for x in targets) or str(sub.get("group_id") or "Plan Group")



# --- Point 14: callback target validation ---
async def _callback_user_allowed(owner, user_id):
    """Ensure a crafted User Management callback can only target a user
    belonging to the current seller/clone owner scope.
    """
    try:
        return bool(await get_user(owner, int(user_id)))
    except (TypeError, ValueError):
        return False


async def _callback_group_allowed(owner, group_id):
    """Ensure a crafted callback cannot select another owner's Plan Group."""
    try:
        return bool(await get_plan_group(owner, str(group_id)))
    except Exception:
        return False


# --- Point 1: restore access after admin extension ---
async def _restore_plan_group_access_after_admin_extend(bot, owner, user_id, group_id, expiry_date=None):
    """Send fresh Plan Group invite links after Give/Extend.

    This is intentionally used for all three states: no previous subscription,
    active subscription, and expired subscription. Expired/kicked users are
    unbanned first so the generated invite can be used normally.
    """
    # Resolve expiry from the persisted subscription if the caller did not
    # provide it (or the fulfillment response omitted it). The database record
    # is the source of truth for the expiry used by Telegram and the revoker.
    if isinstance(expiry_date, str):
        try:
            expiry_date = datetime.fromisoformat(expiry_date.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            expiry_date = None
    if expiry_date is None:
        try:
            saved_subscription = await get_plan_group_subscription(owner, int(user_id), str(group_id))
            expiry_date = (saved_subscription or {}).get("expiry_date")
        except Exception:
            logger.exception(
                "Failed reading saved subscription expiry owner=%s user=%s group=%s",
                owner, user_id, group_id,
            )
    if isinstance(expiry_date, str):
        try:
            expiry_date = datetime.fromisoformat(expiry_date.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            expiry_date = None
    if expiry_date is not None and getattr(expiry_date, "tzinfo", None) is None:
        expiry_date = expiry_date.replace(tzinfo=timezone.utc)
    if expiry_date is not None:
        expiry_date = expiry_date.astimezone(timezone.utc)

    group = await get_plan_group(owner, str(group_id))
    if not group:
        return {"sent": 0, "links": []}
    if expiry_date is None:
        logger.error(
            "Give/Extend: subscription expiry missing in both result and database owner=%s user=%s group=%s",
            owner, user_id, group_id,
        )
        return {"sent": 0, "links": [], "error": "expiry_missing"}

    # Extend existing recorded links to the newly calculated subscription expiry
    # before creating fresh links. The expiry worker can then revoke all links
    # for this subscription at the same final expiry time.
    if expiry_date is not None:
        try:
            from database.subscription_invites import update_active_invite_expiry
            await update_active_invite_expiry(owner, user_id, group_id, expiry_date)
        except Exception:
            logger.exception(
                "Failed updating existing invite expiry owner=%s user=%s group=%s",
                owner, user_id, group_id,
            )

    links = []
    for target in (group.get("targets") or []):
        try:
            chat_id = int(target.get("chat_id"))
        except (TypeError, ValueError):
            continue
        title = str(target.get("title") or chat_id)
        try:
            member = await bot.get_chat_member(chat_id, int(user_id))
            if getattr(member, "status", "") == "kicked":
                try:
                    await bot.unban_chat_member(chat_id, int(user_id), only_if_banned=True)
                except Exception:
                    pass
        except Exception:
            pass
        try:
            # Ask Telegram itself to expire this invite at the subscription's
            # actual expiry. The scheduler still revokes recorded links as a
            # fallback, but the link no longer depends on that worker running.
            telegram_expire_date = None
            if expiry_date is not None:
                normalized_expiry = expiry_date
                if isinstance(normalized_expiry, str):
                    normalized_expiry = datetime.fromisoformat(normalized_expiry.replace("Z", "+00:00"))
                if getattr(normalized_expiry, "tzinfo", None) is None:
                    # MongoDB datetimes in this project are stored as naive UTC when
                    # decoded by PyMongo. Match the expiry worker/database convention.
                    normalized_expiry = normalized_expiry.replace(tzinfo=timezone.utc)
                normalized_expiry = normalized_expiry.astimezone(timezone.utc)
                if normalized_expiry <= datetime.now(timezone.utc):
                    raise ValueError("Subscription expiry is not in the future; refusing to create an unbounded invite link")
                # python-telegram-bot expects a datetime here and serializes it
                # to Telegram's Unix timestamp. Keep the exact subscription expiry.
                telegram_expire_date = normalized_expiry

            # Never fall back to an invite without Telegram-side expiry.
            invite = await bot.create_chat_invite_link(
                chat_id=chat_id,
                member_limit=1,
                expire_date=telegram_expire_date,
                name=f"Subscription access {user_id}",
            )
            from database.subscription_invites import record_subscription_invite
            saved = await record_subscription_invite(
                owner, user_id, chat_id, invite.invite_link,
                expiry_date, group_id=group_id,
            )
            if not saved:
                # Do not deliver a link that cannot be tracked for revocation.
                try:
                    await bot.revoke_chat_invite_link(chat_id=chat_id, invite_link=invite.invite_link)
                except Exception:
                    logger.exception("Could not revoke untracked invite owner=%s user=%s chat=%s", owner, user_id, chat_id)
                raise RuntimeError("Invite expiry record was not saved; invite revoked/not delivered")
            links.append(f"📢 {title}\n{invite.invite_link}")
        except Exception:
            logger.exception(
                "Failed creating Plan Group access link owner=%s user=%s chat=%s",
                owner, user_id, chat_id,
            )

    if links:
        try:
            access_text = (
                "🎉 Your subscription has been updated.\n\n"
                "🔗 Fresh private invite link(s):\n\n"
                + "\n\n".join(links)
            )
            await bot.send_message(
                int(user_id), access_text, disable_web_page_preview=True,
            )
            from handlers.clone.business_notifications import send_business_notification
            await send_business_notification(bot, int(owner), int(user_id), access_text)
        except Exception:
            logger.exception(
                "Failed sending Plan Group access links owner=%s user=%s",
                owner, user_id,
            )
    return {"sent": len(links), "links": links}


async def _delete_tracked_private_messages(bot, owner, user_id):
    """Delete tracked outgoing private-chat messages (Telegram permits only recent messages)."""
    from database.banned_message_tracking import get_tracked_messages, clear_tracked_messages
    message_ids = await get_tracked_messages(owner, user_id)
    deleted = 0
    failed = 0
    for message_id in message_ids:
        try:
            await bot.delete_message(chat_id=int(user_id), message_id=int(message_id))
            deleted += 1
        except Exception:
            # Includes Telegram's 48-hour limit, already-deleted messages and
            # messages that cannot be deleted due to Telegram-side restrictions.
            failed += 1
    await clear_tracked_messages(owner, user_id)
    return deleted, failed


async def _complete_user_ban(bot, owner, user_id, reason, delete_messages=False):
    await set_user_ban(owner, int(user_id), True, str(reason or ""))
    if reason:
        try:
            await bot.send_message(int(user_id), f"🚫 You have been banned.\nReason: {reason}")
        except Exception:
            pass
    if delete_messages:
        return await _delete_tracked_private_messages(bot, owner, user_id)
    return None


async def handle(self, update, context, q, owner, staff, a, role):
    if a == 'a_users':
        context.user_data.clear()
        context.user_data['wait_user_search'] = True
        await q.edit_message_text('👥 User Management\n\nSend User ID or @username to search.', reply_markup=self.back('a_home'))
        return True

    if a.startswith('a_user_view_'):
        try:
            user_id = int(a.replace('a_user_view_', ''))
        except (TypeError, ValueError):
            await q.answer('Invalid user.', show_alert=True)
            return True
        if not await _callback_user_allowed(owner, user_id):
            await q.answer('❌ User is not available in this account.', show_alert=True)
            return True
        await self.show_user_details(q, owner, user_id)
        return True

    if a.startswith('a_user_manage_') or a.startswith('a_user_give_') or a.startswith('a_user_extend_') or a.startswith('a_user_custom_'):
        prefix = next(x for x in ('a_user_manage_', 'a_user_give_', 'a_user_extend_', 'a_user_custom_') if a.startswith(x))
        try:
            user_id = int(a.replace(prefix, ''))
        except (TypeError, ValueError):
            await q.answer('Invalid user.', show_alert=True)
            return True
        if not await _callback_user_allowed(owner, user_id):
            await q.answer('❌ User is not available in this account.', show_alert=True)
            return True

        groups = await get_plan_groups(owner)
        if not groups:
            await q.edit_message_text(
                '🎁 Give / Extend Subscription\n\nNo Plan Group found. Create a Plan Group first.',
                reply_markup=self.back(f'a_user_view_{user_id}'),
            )
            return True

        context.user_data.clear()
        kb = []
        for group in groups:
            gid = str(group.get('group_id') or '').strip()
            if not gid:
                continue
            targets = group.get('targets') or []
            names = [str(x.get('title') or x.get('chat_id')) for x in targets]
            label = 'Group/Channel' if not names else ', '.join(names)
            kb.append([InlineKeyboardButton(
                f'📦 {label[:48]}',
                callback_data=f'a_user_group_select_{user_id}_{gid}',
            )])

        if not kb:
            await q.edit_message_text(
                '🎁 Give / Extend Subscription\n\nNo valid Plan Group found.',
                reply_markup=self.back(f'a_user_view_{user_id}'),
            )
            return True

        kb.append([InlineKeyboardButton('⬅ Back', callback_data=f'a_user_view_{user_id}')])
        await q.edit_message_text(
            '🎁 Give / Extend Subscription\n\nSelect a Plan Group:',
            reply_markup=InlineKeyboardMarkup(kb),
        )
        return True

    if a.startswith('a_user_group_select_'):
        payload = a.replace('a_user_group_select_', '', 1)
        try:
            user_text, gid = payload.split('_', 1)
            user_id = int(user_text)
        except (TypeError, ValueError):
            await q.answer('Invalid Plan Group selection.', show_alert=True)
            return True

        if not await _callback_user_allowed(owner, user_id):
            await q.answer('❌ User is not available in this account.', show_alert=True)
            return True

        group = await get_plan_group(owner, gid)
        if not group:
            await q.edit_message_text(
                '❌ Plan Group not found or is no longer active.',
                reply_markup=self.back(f'a_user_view_{user_id}'),
            )
            return True

        targets = group.get('targets') or []
        names = [str(x.get('title') or x.get('chat_id')) for x in targets]
        label = ', '.join(names) or '-'

        context.user_data.clear()
        context.user_data['wait_user_group_duration'] = user_id
        context.user_data['wait_user_group_duration_gid'] = gid
        await q.edit_message_text(
            '🎁 Extend Subscription\n\n'
            f'📦 Group/Channel: {label}\n\n'
            'Send a custom duration:\n'
            '30m, 12h, 7d, 3mo or 1y.\n\n'
            'Existing active validity will be preserved and the new duration will be added.',
            reply_markup=self.back(f'a_user_view_{user_id}'),
        )
        return True

    if a.startswith('a_user_group_extend_'):
        payload = a.replace("a_user_group_extend_", "", 1)
        try:
            user_text, gid = payload.split("_", 1)
            user_id = int(user_text)
        except (TypeError, ValueError):
            await q.answer("Invalid subscription selection.", show_alert=True)
            return True
        if not await _callback_user_allowed(owner, user_id):
            await q.answer('❌ User is not available in this account.', show_alert=True)
            return True
        if not await _callback_group_allowed(owner, gid):
            await q.answer('❌ Plan Group is not available in this account.', show_alert=True)
            return True

        duration_text = str(context.user_data.get('user_custom_duration_text') or '').strip().lower()
        try:
            duration_minutes = _duration_minutes(duration_text)
            if duration_minutes <= 0:
                raise ValueError
        except (TypeError, ValueError):
            await q.answer('Duration expired. Start Extend Subscription again.', show_alert=True)
            return True

        # Give / Extend uses one unified operation:
        # - no previous subscription -> create it (Give)
        # - active subscription -> add duration to current expiry (Extend)
        # - expired subscription -> reactivate from now and add duration
        # The Plan Group selected above is always the target scope.
        group = await get_plan_group(owner, gid)
        targets = (group or {}).get('targets') or []
        target_ids = []
        for item in targets:
            try:
                target_ids.append(int(item.get('chat_id')))
            except (TypeError, ValueError, AttributeError):
                pass
        if not target_ids:
            target_ids = [int(x) for x in ((group or {}).get('chat_ids') or [])]
        if not target_ids:
            await q.edit_message_text(
                '❌ This Plan Group has no connected Group/Channel.',
                reply_markup=self.back(f'a_user_view_{user_id}'),
            )
            return True

        previous = await get_plan_group_subscription(owner, user_id, gid)
        previous_expiry = (previous or {}).get('expiry_date')
        if previous_expiry and getattr(previous_expiry, 'tzinfo', None) is None:
            previous_expiry = previous_expiry.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        was_active = bool(
            previous
            and previous.get('active')
            and previous_expiry
            and previous_expiry > now
        )

        result = await fulfill_plan_group_subscription(
            owner, user_id,
            f'admin_extend:{owner}:{user_id}:{gid}:{uuid4().hex}',
            gid,
            (previous or {}).get('plan') or 'Admin Subscription',
            duration_minutes,
            amount=0,
            duration_text=duration_text,
            target_chat_ids=target_ids,
        )

        # All three cases must deliver fresh invite links: new subscription,
        # active extension, and expired-subscription reactivation.
        saved_expiry = result.get("expiry_date") or (result.get("subscription") or {}).get("expiry_date")
        await _restore_plan_group_access_after_admin_extend(context.bot, owner, user_id, gid, saved_expiry)
        context.user_data.clear()

        status_text = 'extended' if was_active else ('reactivated' if previous else 'created')
        try:
            await q.edit_message_text(
                '✅ Subscription updated successfully.\n\n'
                f'📦 Plan Group: {await _group_label(owner, result.get("subscription") or {"group_id": gid, "target_chat_ids": target_ids})}\n'
                f'📅 Duration added: {duration_text}\n'
                f'🔄 Status: {status_text.title()}\n'
                f'⏳ New expiry: {self.format_dt(result.get("expiry_date"), await self.seller_timezone(owner))}',
                reply_markup=self.back(f'a_user_view_{user_id}'),
            )
        except Exception:
            await self.show_user_details(q, owner, user_id)
        return True

    if a.startswith('a_user_group_remove_'):
        payload = a.replace("a_user_group_remove_", "", 1)
        try:
            user_text, gid = payload.split("_", 1)
            user_id = int(user_text)
        except (TypeError, ValueError):
            await q.answer("Invalid subscription selection.", show_alert=True)
            return True
        if not await _callback_user_allowed(owner, user_id):
            await q.answer('❌ User is not available in this account.', show_alert=True)
            return True
        if not await _callback_group_allowed(owner, gid):
            await q.answer('❌ Plan Group is not available in this account.', show_alert=True)
            return True
        result = await remove_plan_group_subscription(owner, user_id, gid)
        if result.get('removed'):
            try:
                from database.subscription_invites import revoke_subscription_invites
                await revoke_subscription_invites(context.bot, owner, user_id=user_id, group_id=gid)
            except Exception:
                logger.exception("Invite revocation on admin Plan Group removal failed owner=%s user=%s group=%s", owner, user_id, gid)
        if not result.get('removed'):
            await q.edit_message_text('❌ Plan Group subscription is no longer active.', reply_markup=self.back(f'a_user_view_{user_id}'))
            return True

        for chat_id in result.get('target_chat_ids', []):
            try:
                member = await context.bot.get_chat_member(chat_id, user_id)
                if getattr(member, 'status', '') in {'creator', 'administrator'}:
                    continue
                await context.bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
                await context.bot.unban_chat_member(chat_id=chat_id, user_id=user_id, only_if_banned=True)
            except TelegramError as exc:
                logger.warning('Plan Group removal failed owner=%s user=%s chat=%s: %s', owner, user_id, chat_id, exc)
            except Exception:
                logger.exception('Unexpected Plan Group removal failure owner=%s user=%s chat=%s', owner, user_id, chat_id)

        try:
            await context.bot.send_message(user_id, '❌ Your Plan Group subscription was removed by admin.')
        except Exception:
            pass

        # A removed Plan Group frees capacity immediately. Resume previously
        # blocked plan selections for this seller/clone without waiting for a
        # seller-plan upgrade. The recovery routine re-checks capacity per item.
        try:
            from services.bot_manager import bot_manager
            seller_account_id = int(
                context.application.bot_data.get('seller_account_id') or owner
            )
            await bot_manager.resume_pending_limited_purchases(seller_account_id)
        except Exception:
            logger.exception(
                'Could not resume limited plan selections after admin removal owner=%s user=%s group=%s',
                owner, user_id, gid,
            )

        await self.show_user_details(q, owner, user_id)
        return True

    if a.startswith('a_user_remove_'):
        user_id = int(a.replace('a_user_remove_', ''))
        rows = await get_user_plan_group_subscriptions(owner, user_id)
        now_utc = datetime.now(timezone.utc)
        active_rows = []
        for sub in rows:
            if not sub.get('active'):
                continue
            expiry = sub.get('expiry_date')
            if expiry:
                # MongoDB may return a naive datetime while `now_utc` is aware.
                # Treat naive stored datetimes as UTC before comparing.
                if isinstance(expiry, datetime) and expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=timezone.utc)
                elif isinstance(expiry, datetime):
                    expiry = expiry.astimezone(timezone.utc)
                if expiry <= now_utc:
                    continue
            active_rows.append(sub)
        if not active_rows:
            await q.edit_message_text('❌ No active Plan Group subscription found.', reply_markup=self.back(f'a_user_view_{user_id}'))
            return True
        kb = []
        for sub in active_rows:
            gid = str(sub.get('group_id') or '')
            if not gid:
                continue
            kb.append([InlineKeyboardButton(
                f"📦 {sub.get('plan') or 'Plan'} — {(await _group_label(owner, sub))[:40]}",
                callback_data=f'a_user_group_remove_{user_id}_{gid}',
            )])
        kb.append([InlineKeyboardButton('⬅ Back', callback_data=f'a_user_view_{user_id}')])
        await q.edit_message_text(
            '❌ Remove Plan Group Subscription\n\nSelect the subscription to remove:',
            reply_markup=InlineKeyboardMarkup(kb),
        )
        return True

    if a.startswith('a_user_apply_'):
        # Legacy plan buttons are intentionally no longer used by User Management.
        await q.answer('Please use the Plan Group subscription selector.', show_alert=True)
        return True

    if a.startswith('a_user_ban_') and not a.startswith(('a_user_ban_mode_', 'a_user_ban_confirm_')):
        try:
            user_id = int(a.replace('a_user_ban_', ''))
        except (TypeError, ValueError):
            await q.answer('Invalid user.', show_alert=True)
            return True
        if not await _callback_user_allowed(owner, user_id):
            await q.answer('❌ User is not available in this account.', show_alert=True)
            return True
        context.user_data.clear()
        kb = [
            [InlineKeyboardButton('🚫 Ban User Only', callback_data=f'a_user_ban_mode_{user_id}_only')],
            [InlineKeyboardButton('🗑 Ban + Delete Bot Messages', callback_data=f'a_user_ban_mode_{user_id}_delete')],
            [InlineKeyboardButton('⬅ Back', callback_data=f'a_user_view_{user_id}')],
        ]
        await q.edit_message_text('🚫 Select Ban Action', reply_markup=InlineKeyboardMarkup(kb))
        return True

    if a.startswith('a_user_ban_mode_'):
        try:
            payload = a[len('a_user_ban_mode_'):]
            user_id_text, mode = payload.rsplit('_', 1)
            user_id = int(user_id_text)
        except (TypeError, ValueError):
            await q.answer('Invalid ban action.', show_alert=True)
            return True
        if mode not in ('only', 'delete') or not await _callback_user_allowed(owner, user_id):
            await q.answer('❌ Invalid action or user.', show_alert=True)
            return True
        context.user_data.clear()
        context.user_data['wait_user_ban_reason'] = user_id
        context.user_data['wait_user_ban_delete_messages'] = (mode == 'delete')
        kb = [[InlineKeyboardButton('✅ Confirm', callback_data=f'a_user_ban_confirm_{user_id}_{mode}')],
              [InlineKeyboardButton('⬅ Back', callback_data=f'a_user_ban_{user_id}')]]
        if mode == 'delete':
            header = (
                '🗑 Ban + Delete Bot Messages\\n\\n'
                '🚫 Send banned reason\\n\\n'
                '⚠️ Bot messages up to 48 hours old can be deleted.'
            )
        else:
            header = '🚫 Send banned reason'
        await q.edit_message_text(header, reply_markup=InlineKeyboardMarkup(kb))
        return True

    if a.startswith('a_user_ban_confirm_'):
        try:
            _, _, _, _, user_id_text, mode = a.split('_', 5)
            user_id = int(user_id_text)
        except (TypeError, ValueError):
            await q.answer('Invalid confirmation.', show_alert=True)
            return True
        if mode not in ('only', 'delete') or not await _callback_user_allowed(owner, user_id):
            await q.answer('❌ Invalid action or user.', show_alert=True)
            return True
        context.user_data.clear()
        result = await _complete_user_ban(context.bot, owner, user_id, '', mode == 'delete')
        await self.show_user_details(q, owner, user_id)
        if result is not None:
            await q.answer(f'Banned. Deleted {result[0]} tracked messages; {result[1]} could not be deleted.', show_alert=True)
        else:
            await q.answer('User banned without a reason.')
        return True

    if a.startswith('a_user_unban_'):
        try:
            user_id = int(a.replace('a_user_unban_', ''))
        except (TypeError, ValueError):
            await q.answer('Invalid user.', show_alert=True)
            return True
        if not await _callback_user_allowed(owner, user_id):
            await q.answer('❌ User is not available in this account.', show_alert=True)
            return True
        await set_user_ban(owner, user_id, False, '')
        try:
            await context.bot.send_message(user_id, '✅ You have been unbanned.')
        except Exception:
            pass
        await self.show_user_details(q, owner, user_id)
        return True

    return False
