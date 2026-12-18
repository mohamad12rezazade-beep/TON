import os
import random
import asyncpg

from decimal import Decimal, InvalidOperation
from telegram import (
    Update,
    ReplyKeyboardMarkup
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters
)

BOT_TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")

CHANNEL = "@gbp_ton"
ADMIN_CHANNEL = "@gbp_ton"

db = None

MENU = ReplyKeyboardMarkup(
    [
        ["برداشت تون", "رفرالگیری"],
        ["موجودی"]
    ],
    resize_keyboard=True
)


async def connect_db():
    global db
    db = await asyncpg.create_pool(DATABASE_URL)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user

    args = context.args
    referrer = None

    if args:
        try:
            referrer = int(args[0])
            if referrer == user.id:
                referrer = None
        except ValueError:
            referrer = None

    async with db.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO users (user_id, username, referrer)
            VALUES ($1, $2, $3)
            ON CONFLICT (user_id) DO NOTHING
            """,
            user.id,
            user.username,
            referrer
        )

    a = random.randint(1, 10)
    b = random.randint(1, 10)

    context.user_data["captcha"] = a + b
    context.user_data["step"] = "captcha"

    await update.message.reply_text(
        f"برای ورود به ربات جواب این سؤال را بفرست:\n\n"
        f"{a} + {b} = ?"
    )


async def check_membership(user_id):
    try:
        member = await app_bot.get_chat_member(
            CHANNEL,
            user_id
        )

        return member.status in [
            "member",
            "administrator",
            "creator"
        ]

    except Exception:
        return False


async def show_menu(update):
    await update.message.reply_text(
        "به ربات خوش آمدی.",
        reply_markup=MENU
    )


async def submit_withdrawal(user_id, amount, wallet):
    async with db.acquire() as conn:
        async with conn.transaction():

            user = await conn.fetchrow(
                """
                SELECT balance
                FROM users
                WHERE user_id = $1
                FOR UPDATE
                """,
                user_id
            )

            if not user:
                return False, "حساب پیدا نشد."

            balance = Decimal(str(user["balance"]))

            if balance < amount:
                return False, "موجودی کافی نیست."

            withdrawal_id = await conn.fetchval(
                """
                INSERT INTO withdrawals
                (user_id, amount, wallet)
                VALUES ($1, $2, $3)
                RETURNING id
                """,
                user_id,
                amount,
                wallet
            )

            await conn.execute(
                """
                UPDATE users
                SET balance = balance - $1
                WHERE user_id = $2
                """,
                amount,
                user_id
            )

    return True, f"درخواست آزمایشی شماره {withdrawal_id} ثبت شد."


async def handle_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    user = update.effective_user
    message = update.message.text

    step = context.user_data.get("step")

    # CAPTCHA
    if step == "captcha":
        try:
            answer = int(message)
        except ValueError:
            await update.message.reply_text("فقط عدد بفرست.")
            return

        if answer != context.user_data["captcha"]:
            await update.message.reply_text(
                "جواب اشتباه است. دوباره /start بزن."
            )
            return

        context.user_data["step"] = "membership"

        is_member = await check_membership(user.id)

        if not is_member:
            await update.message.reply_text(
                f"ابتدا عضو کانال شو:\n{CHANNEL}\n\n"
                "بعد دوباره /start بزن."
            )
            return

        async with db.acquire() as conn:
            await conn.execute(
                """
                UPDATE users
                SET verified = TRUE
                WHERE user_id = $1
                """,
                user.id
            )

        context.user_data["step"] = None
        await show_menu(update)
        return

    # MEMBERSHIP
    if step == "membership":
        is_member = await check_membership(user.id)

        if not is_member:
            await update.message.reply_text(
                f"ابتدا عضو کانال شو: {CHANNEL}"
            )
            return

        async with db.acquire() as conn:
            await conn.execute(
                """
                UPDATE users
                SET verified = TRUE
                WHERE user_id = $1
                """,
                user.id
            )

        context.user_data["step"] = None
        await show_menu(update)
        return

    # VERIFY USER
    async with db.acquire() as conn:
        verified = await conn.fetchval(
            """
            SELECT verified FROM users
            WHERE user_id = $1
            """,
            user.id
        )

    if not verified:
        await update.message.reply_text(
            "برای ورود دوباره /start را بزن."
        )
        return

    # BALANCE
    if message == "موجودی":
        async with db.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT balance, referral_count
                FROM users
                WHERE user_id = $1
                """,
                user.id
            )

        await update.message.reply_text(
            f"موجودی آزمایشی: {row['balance']}\n"
            f"تعداد رفرال: {row['referral_count']}"
        )
        return

    # REFERRAL
    if message == "رفرالگیری":
        bot = await context.bot.get_me()

        link = f"https://t.me/{bot.username}?start={user.id}"

        await update.message.reply_text(
            "لینک دعوت شما:\n" + link
        )
        return

    # WITHDRAWAL
    if message == "برداشت تون":
        context.user_data["step"] = "withdraw_amount"

        await update.message.reply_text(
            "مبلغ اعتبار آزمایشی را وارد کن.\n"
            "حداقل مقدار 0.2 است."
        )
        return

    # WITHDRAW AMOUNT
    if step == "withdraw_amount":
        try:
            amount = Decimal(message)
            if not amount.is_finite():
                raise InvalidOperation
        except InvalidOperation:
            await update.message.reply_text(
                "مبلغ معتبر وارد کن."
            )
            return

        if amount < Decimal("0.2"):
            await update.message.reply_text(
                "حداقل مقدار 0.2 است."
            )
            return

        context.user_data["withdraw_amount"] = str(amount)
        context.user_data["step"] = "withdraw_wallet"

        await update.message.reply_text(
            "آدرس کیف پول را وارد کن."
        )
        return

    # WITHDRAW WALLET
    if step == "withdraw_wallet":
        wallet = message.strip()

        if len(wallet) < 10:
            await update.message.reply_text(
                "آدرس واردشده معتبر نیست."
            )
            return

        amount = Decimal(
            context.user_data["withdraw_amount"]
        )

        success, result = await submit_withdrawal(
            user.id,
            amount,
            wallet
        )

        context.user_data["step"] = None

        await update.message.reply_text(result)

        if success:
            try:
                await context.bot.send_message(
                    ADMIN_CHANNEL,
                    f"درخواست آزمایشی برداشت\n"
                    f"کاربر: {user.id}\n"
                    f"مبلغ اعتبار: {amount}\n"
                    f"شماره درخواست: {result}"
                )
            except Exception:
                pass

        return

    await update.message.reply_text(
        "از دکمه‌های منو استفاده کن.",
        reply_markup=MENU
    )


async def main():
    global app_bot

    await connect_db()

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .build()
    )

    app_bot = application.bot

    application.add_handler(
        CommandHandler("start", start)
    )

    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            handle_message
        )
    )

    await application.initialize()
    await application.start()
    await application.updater.start_polling()

    print("Bot started")

    import asyncio
    await asyncio.Event().wait()


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
