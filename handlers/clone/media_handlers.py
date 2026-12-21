"""Focused clone-bot feature mixin; behavior preserved from services.bot_manager."""

from handlers.common.clone_context import *


class CloneMediaHandlersMixin:
    async def welcome_media_handler(self,update:Update,context:ContextTypes.DEFAULT_TYPE):
        owner=self.owner(context)
        if update.effective_user.id!=self.seller_account(context):
            return
        if context.user_data.get("wait_support_ar_media"):
            keyword=context.user_data["wait_support_ar_media"]
            msg=update.effective_message; media_type=""; file_id=""
            if msg.photo: media_type="photo"; file_id=msg.photo[-1].file_id
            elif msg.video: media_type="video"; file_id=msg.video.file_id
            elif msg.animation: media_type="animation"; file_id=msg.animation.file_id
            elif msg.document: media_type="document"; file_id=msg.document.file_id
            if not file_id: await msg.reply_text("❌ Send a photo, video, GIF or document."); return
            await save_support_auto_reply(owner,keyword,media_type=media_type,media_file_id=file_id)
            context.user_data.clear(); await msg.reply_text("✅ Media saved",reply_markup=self.support_auto_reply_edit_menu(keyword, await get_support_auto_reply(owner, keyword)))
            raise ApplicationHandlerStop
        if context.user_data.get("wait_support_tpl_media"):
            command=context.user_data["wait_support_tpl_media"]
            msg=update.effective_message; media_type=""; file_id=""
            if msg.photo: media_type="photo"; file_id=msg.photo[-1].file_id
            elif msg.video: media_type="video"; file_id=msg.video.file_id
            elif msg.animation: media_type="animation"; file_id=msg.animation.file_id
            elif msg.document: media_type="document"; file_id=msg.document.file_id
            if not file_id: await msg.reply_text("❌ Photo, video, GIF ya document bhejo."); return
            await save_support_template(owner,command,media_type=media_type,media_file_id=file_id)
            context.user_data.clear(); await msg.reply_text("✅ Template media saved",reply_markup=self.support_template_edit_menu(command, await get_support_template(owner, command)))
            raise ApplicationHandlerStop
        if not context.user_data.get("wait_welcome_media"): return
        msg=update.effective_message; media_type=""; file_id=""
        if msg.photo: media_type="photo"; file_id=msg.photo[-1].file_id
        elif msg.video: media_type="video"; file_id=msg.video.file_id
        elif msg.animation: media_type="animation"; file_id=msg.animation.file_id
        elif msg.document: media_type="document"; file_id=msg.document.file_id
        if not file_id: await msg.reply_text("❌ Send photo, video, GIF or document."); return
        await set_seller_setting(owner,"welcome_media_type",media_type)
        await set_seller_setting(owner,"welcome_media_file_id",file_id)
        context.user_data.clear(); await msg.reply_text("✅ Welcome media saved. Use 👀 Full Preview to check it.",reply_markup=self.welcome_media_menu(True))
        raise ApplicationHandlerStop

    async def seller_qr_upload_handler(self, update:Update, context:ContextTypes.DEFAULT_TYPE):
        """Handle clone-specific manual-payment QR photos and videos."""
        if not context.user_data.get("wait_qr"):
            return

        owner = self.owner(context)
        user = update.effective_user
        if not user or int(user.id) != int(self.seller_account(context)):
            return

        msg = update.effective_message
        file_id = ""
        media_type = ""
        if msg and msg.photo:
            file_id = msg.photo[-1].file_id
            media_type = "photo"
        elif msg and msg.video:
            file_id = msg.video.file_id
            media_type = "video"
        elif msg and msg.document:
            mime = str(msg.document.mime_type or "").lower()
            if mime.startswith("image/"):
                file_id = msg.document.file_id
                media_type = "image_document"
            elif mime.startswith("video/"):
                file_id = msg.document.file_id
                media_type = "video_document"

        if not file_id:
            if msg:
                await msg.reply_text("❌ Send a QR image or video file (photo, image document, video or MP4 document).")
            return

        try:
            bot_id = int(context.application.bot_data.get("seller_bot_id") or 0)
            if not bot_id:
                raise RuntimeError("Clone bot id is missing")

            saved = await set_bot_payment_qr(bot_id, file_id, media_type)
            if not saved:
                raise RuntimeError(f"Clone bot record not found: {bot_id}")

            clone_record = await get_bot_by_bot_id(bot_id)
            if clone_record and int(clone_record.get("data_owner_id") or 0) == int(owner):
                await set_seller_setting(owner, "upi_qr_file_id", file_id)
                await set_seller_setting(owner, "upi_qr_media_type", media_type)

            stored = await get_bot_payment_media(bot_id)
            if stored.get("file_id") != file_id or stored.get("media_type") != media_type:
                raise RuntimeError(f"Payment media verification failed for bot_id={bot_id}")

            chat_id = int(context.user_data.get("manual_editor_chat_id") or msg.chat_id)
            prompt_id = context.user_data.get("manual_editor_prompt_id")
            context.user_data.clear()
            from handlers.clone.manual_payment_ui import render_clone_manual_payment_editor
            await render_clone_manual_payment_editor(
                context.bot, chat_id, owner, bot_id, delete_message_id=prompt_id,
            )
            logger.info("Seller payment media saved bot_id=%s owner_id=%s type=%s", bot_id, owner, media_type)
        except Exception:
            logger.exception("Failed to save seller payment media owner_id=%s", owner)
            await msg.reply_text("❌ Payment media could not be saved. Please try again.")
        raise ApplicationHandlerStop

    async def photo_handler(self,update:Update,context:ContextTypes.DEFAULT_TYPE):
        owner=self.owner(context)

        if context.user_data.get("waiting_child_screenshot"):
            plan=context.user_data.get("selected_child_plan")
            if not plan: await update.effective_message.reply_text("Select a plan first"); return
            photo=update.effective_message.photo[-1]
            unique=getattr(photo,"file_unique_id","")

            async def _close_child_payment_page():
                chat_id = context.user_data.pop("child_payment_page_chat_id", None)
                message_id = context.user_data.pop("child_payment_page_message_id", None)
                if chat_id and message_id:
                    try:
                        await context.bot.delete_message(chat_id=int(chat_id), message_id=int(message_id))
                    except TelegramError:
                        logger.debug("Could not delete submitted child payment page chat_id=%s message_id=%s", chat_id, message_id)

            if not await reserve_payment_fingerprint("child",owner,unique,update.effective_user.id):
                await _close_child_payment_page()
                context.user_data.clear()
                await update.effective_message.reply_text("⚠️ This payment screenshot was already submitted. Send a new genuine payment proof.")
                return
            p=await create_payment(owner,update.effective_user.id,plan,photo.file_id)
            await _close_child_payment_page()
            context.user_data.clear()
            await audit("child_payment_submitted",update.effective_user.id,owner,{"payment_id":p.get("payment_id")})
            kb=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "✅ Approve",
                        callback_data=f"a_pay_ok_{p['payment_id']}",
                    ),
                    InlineKeyboardButton(
                        "❌ Reject",
                        callback_data=f"a_pay_no_{p['payment_id']}",
                    ),
                ]
            ])

            caption=await self.payment_details_caption(
                owner,
                p,
                status="pending",
            )

            # `owner` is the clone-specific data scope. For a seller with multiple
            # clone bots it can be the clone bot ID, which is NOT the seller's
            # Telegram chat ID. Always deliver the approval notification to the
            # actual seller account while keeping the payment itself stored under
            # the clone-specific owner/data scope.
            seller_account_id = self.seller_account(context)
            recipients = {int(seller_account_id)}
            try:
                for staff_row in await list_staff(owner):
                    if staff_row.get("status") != "active":
                        continue
                    permissions = staff_row.get("permissions") or []
                    if "*" in permissions or "payments" in permissions:
                        recipients.add(int(staff_row["user_id"]))
            except Exception:
                logger.exception(
                    "Failed to load payment notification staff owner=%s payment=%s",
                    owner, p.get("payment_id"),
                )

            # A screenshot submission should be acknowledged immediately.
            # Sending the staff fan-out (and saving message references) is done
            # in the background so slow Telegram/DB operations cannot delay the
            # user's confirmation message. Existing notification behavior is
            # preserved; only the order/timing is optimized.
            await update.effective_message.reply_text(
                "✅ Payment screenshot submitted successfully. Waiting for approval."
            )

            async def _dispatch_manual_payment_notifications():
                try:
                    notification_messages = []
                    for recipient_id in recipients:
                        try:
                            sent_message = await context.bot.send_photo(
                                chat_id=recipient_id,
                                photo=p["screenshot_file_id"],
                                caption=caption,
                                reply_markup=kb,
                            )
                            notification_messages.append({
                                "chat_id": int(recipient_id),
                                "message_id": int(sent_message.message_id),
                            })
                        except TelegramError:
                            logger.exception(
                                "Manual payment notification failed: owner=%s recipient=%s payment_id=%s",
                                owner, recipient_id, p.get("payment_id"),
                            )

                    if notification_messages:
                        await add_payment_notification_messages(
                            owner, p["payment_id"], notification_messages
                        )
                    else:
                        logger.error(
                            "No payment notification recipient succeeded: owner=%s payment_id=%s",
                            owner, p.get("payment_id"),
                        )
                except Exception:
                    logger.exception(
                        "Manual payment notification dispatch failed: owner=%s payment_id=%s",
                        owner, p.get("payment_id"),
                    )

            # Do not await the staff notification fan-out.
            context.application.create_task(
                _dispatch_manual_payment_notifications(),
                update=update,
            )
            await audit(
                'child_payment_submitted',
                update.effective_user.id,
                owner,
                {"payment_id": p.get("payment_id")},
            )

            raise ApplicationHandlerStop

            await update.effective_message.reply_text(
                "✅ Payment screenshot submitted successfully. Waiting for approval."
            )
            raise ApplicationHandlerStop

    async def forward_handler(self,update:Update,context:ContextTypes.DEFAULT_TYPE):
        owner=self.owner(context)
        if update.effective_user.id!=self.seller_account(context) or not context.user_data.get("wait_channel"): return
        m=update.effective_message; chat=getattr(m,"forward_from_chat",None)
        if chat is None:
            origin=getattr(m,"forward_origin",None); chat=getattr(origin,"chat",None)
        if chat is None:
            await m.reply_text(
                "❌ Forward se group detect nahi hua.\n\n"
                "Easy method: child bot ko group me Admin banao, phir group ke andar /connectgroup bhejo."
            )
            return
        await add_channel(owner,chat.id,chat.title or "Unknown",getattr(chat,"type","unknown")); context.user_data.clear(); await m.reply_text("✅ Channel/group added",reply_markup=self.channels_menu())

