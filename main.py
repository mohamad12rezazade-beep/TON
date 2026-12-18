
import os
import asyncio
import random
from decimal import Decimal, InvalidOperation

import asyncpg
from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

TOKEN = os.environ["BOT_TOKEN"]
DATABASE_URL = os.environ["DATABASE_URL"]
CHANNEL = "@gbp_ton"
ADMIN_CHANNEL = os.environ.get("ADMIN_CHANNEL", "@gbp_ton")

db = None

MENU = ReplyKeyboardMarkup(
    [
        ["برداشت تون", "رفرالگیری"],
        ["موجودی"],
    ],
    resize_keyboard=True,
)


async def connect_db():
    global db
    db = await asyncpg.connect(DATABASE_URL)


async def is_member(context, user_id):
    try:
        member = await context.bot.get_chat_member(CHANNEL, user_id)
        return member.status in ("member", "administrator", "creator")
    except Exception:
        return False


async def ask_captcha(update, context):
    a = random.randint(2, 9)
    b = random.randint(1, 9)
    context.user_data["captcha"] = a + b
    context.user_data["verified"] = False

    await update.message.reply_text(
        f"برای ورود به ربات پاسخ بده:\n{a} + {b} = ؟"
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    referrer = None

    if context.args:
        try:
            candidate = int(context.args[0])
            if candidate != user.id:
                referrer = candidate
        except ValueError:
            pass

    await db.execute(
        """
        INSERT INTO users(user_id, username, referrer)
        VALUES($1, $2, $3)
        ON CONFLICT(user_id) DO UPDATE
        SET username = EXCLUDED.username
        """,
        user.id,
        user.username,
        referrer,
    )

    await ask_captcha(update, context)


async def verify_user(update, context, user_id):
    if not await is_member(context, user_id):
        await update.message.reply_text(
            f"برای استفاده از ربات ابتدا عضو کانال {CHANNEL} شو، "
            "سپس دوباره /start را بزن."
        )
        return False

    row = await db.fetchrow(
        """
        UPDATE users
        SET verified = TRUE
        WHERE user_id = $1 AND verified = FALSE
        RETURNING referrer
        """,
        user_id,
    )

    if row and row["referrer"]:
        await db.execute(
            """
            UPDATE users
            SET referral_count = referral_count + 1
            WHERE user_id = $1
            """,
            row["referrer"],
        )

    context.user_data["verified"] = True
    await update.message.reply_text(
        "ورود شما تأیید شد.",
        reply_markup=MENU,
    )
    return True


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    message = update.message.text.strip()

    if not context.user_data.get("verified"):
        try:
            answer = int(message)
        except ValueError:
            await update.message.reply_text("لطفاً پاسخ عددی کپچا را وارد کن.")
            return

        if answer != context.user_data.get("captcha"):
            await update.message.reply_text("پاسخ درست نیست.")
            await ask_captcha(update, context)
            return

        await verify_user(update, context, user_id)
        return

    if not await is_member(context, user_id):
        context.user_data["verified"] = False
        await update.message.reply_text(
            f"برای ادامه باید عضو {CHANNEL} باشی. بعد از عضویت /start را بزن."
        )
        return

    if message == "موجودی":
        row = await db.fetchrow(
            "SELECT balance, referral_count FROM users WHERE user_id=$1",
            user_id,
        )
        await update.message.reply_text(
            f"موجودی ثبت‌شده: {row['balance']} TON\n"
            f"تعداد دعوت‌های تأییدشده: {row['referral_count']}",
            reply_markup=MENU,
        )

    elif message == "رفرالگیری":
        bot = await context.bot.get_me()
        link = f"https://t.me/{bot.username}?start={user_id}"
        row = await db.fetchrow(
            "SELECT referral_count FROM users WHERE user_id=$1",
            user_id,
        )
        await update.message.reply_text(
            f"لینک دعوت اختصاصی شما:\n{link}\n\n"
            f"دعوت‌های تأییدشده: {row['referral_count']}",
            reply_markup=MENU,
        )

    elif message == "برداشت تون":
        context.user_data["state"] = "amount"
        await update.message.reply_text(
            "مبلغ درخواست را به TON وارد کن (حداقل 0.2):"
        )

    elif context.user_data.get("state") == "amount":
        try:
            amount = Decimal(message)
            if not amount.is_finite() or amount < Decimal("0.2"):
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            await update.message.reply_text("مبلغ واردشده معتبر نیست.")
            return

        context.user_data["amount"] = str(amount)
        context.user_data["state"] = "wallet"
        await update.message.reply_text("آدرس کیف پول TON را وارد کن:")

    elif context.user_data.get("state") == "wallet":
        wallet = message

        if len(wallet) < 20 or len(wallet) > 128:
            await update.message.reply_text("آدرس واردشده معتبر به نظر نمی‌رسد.")
            return

        amount = Decimal(context.user_data["amount"])

        request_id = await db.fetchval(
            """
            INSERT INTO withdrawals(user_id, amount, wallet)
            VALUES($1, $2, $3)
            RETURNING id
            """,
            user_id,
            amount,
            wallet,
        )

        await context.bot.send_message(
            chat_id=ADMIN_CHANNEL,
            text=(
                f"درخواست برداشت جدید\n"
                f"شماره درخواست: {request_id}\n"
                f"شناسه کاربر: {user_id}\n"
                f"مبلغ درخواستی: {amount} TON\n"
                f"کیف پول: {wallet}\n"
                f"وضعیت: در انتظار بررسی"
            ),
        )

        context.user_data.pop("state", None)
        context.user_data.pop("amount", None)

        await update.message.reply_text(
            f"درخواست شماره {request_id} ثبت شد و برای بررسی مدیر ارسال شد.",
            reply_markup=MENU,
        )

    else:
        await update.message.reply_text(
            "لطفاً از دکمه‌های منو استفاده کن.",
            reply_markup=MENU,
        )


async def main():
    await connect_db()

    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message)
    )

    await app.initialize()
    await app.start()
    await app.updater.start_polling()

    print("Bot started")
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
