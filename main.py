
import os
import random
import logging
from decimal import Decimal, InvalidOperation

from telegram import (
    Update,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)
from supabase import create_client

# =========================
# CONFIG
# =========================

TOKEN = os.environ["BOT_TOKEN"]
SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]

CHANNEL = "@gbp_ton"

db = create_client(SUPABASE_URL, SUPABASE_KEY)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# =========================
# MENU - NORMAL BUTTONS
# =========================

MENU = ReplyKeyboardMarkup(
    [
        ["💎 برداشت TON", "👥 رفرال‌گیری"],
        ["💰 موجودی"],
    ],
    resize_keyboard=True,
)

JOIN_MENU = ReplyKeyboardMarkup(
    [["✅ عضو شدم"]],
    resize_keyboard=True,
)

# =========================
# DATABASE
# =========================

def get_user(user_id):
    result = (
        db.table("users")
        .select("*")
        .eq("telegram_id", user_id)
        .execute()
    )

    return result.data[0] if result.data else None


def create_user(user_id, username, referrer=None):
    db.table("users").insert({
        "telegram_id": user_id,
        "username": username,
        "referred_by": referrer,
        "balance": 0,
        "referral_count": 0,
        "captcha_passed": False,
    }).execute()


def update_user(user_id, data):
    db.table("users").update(data).eq(
        "telegram_id", user_id
    ).execute()


# =========================
# CAPTCHA
# =========================

def make_captcha():
    a = random.randint(2, 9)
    b = random.randint(2, 9)
    return a, b, str(a + b)


async def start_captcha(update, context):
    a, b, answer = make_captcha()

    context.user_data["captcha_answer"] = answer
    context.user_data["state"] = "captcha"

    await update.message.reply_text(
        f"🔐 لطفاً کپچا را حل کن:\n\n"
        f"{a} + {b} = ؟\n\n"
        "جواب را به صورت عدد بفرست.",
        reply_markup=ReplyKeyboardRemove()
    )


# =========================
# JOIN CHECK
# =========================

async def is_member(bot, user_id):
    try:
        member = await bot.get_chat_member(
            CHANNEL,
            user_id
        )

        return member.status in [
            "member",
            "administrator",
            "creator",
        ]

    except Exception:
        logger.exception("Membership check failed")
        return False


async def require_join(update, context):
    user_id = update.effective_user.id

    if not await is_member(context.bot, user_id):
        context.user_data["state"] = "join"

        await update.message.reply_text(
            f"برای استفاده از ربات ابتدا عضو کانال شو:\n"
            f"https://t.me/{CHANNEL[1:]}\n\n"
            "بعد از عضویت دکمه زیر را بزن.",
            reply_markup=JOIN_MENU,
        )

        return False

    return True


# =========================
# REFERRAL
# =========================

def register_referral(referrer, referred):
    if referrer == referred:
        return

    owner = get_user(referrer)

    if not owner:
        return

    existing = (
        db.table("referrals")
        .select("id")
        .eq("referred_id", referred)
        .execute()
    )

    if existing.data:
        return

    db.table("referrals").insert({
        "referrer_id": referrer,
        "referred_id": referred,
    }).execute()

    db.table("users").update({
        "referral_count": owner["referral_count"] + 1,
    }).eq("telegram_id", referrer).execute()


# =========================
# START
# =========================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    user_id = user.id

    account = get_user(user_id)

    if not account:
        referrer = None

        if context.args:
            payload = context.args[0]

            if payload.startswith("ref_"):
                try:
                    candidate = int(payload[4:])

                    if candidate != user_id:
                        referrer = candidate

                except ValueError:
                    pass

        create_user(
            user_id,
            user.username,
            referrer
        )

        account = get_user(user_id)

    if not account["captcha_passed"]:
        await start_captcha(update, context)
        return

    if not await require_join(update, context):
        return

    await update.message.reply_text(
        "سلام! به ربات خوش آمدی.",
        reply_markup=MENU
    )


# =========================
# MAIN MESSAGE HANDLER
# =========================

async def messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text = update.message.text

    account = get_user(user_id)

    if not account:
        await update.message.reply_text(
            "ابتدا /start را بزن."
        )
        return

    # CAPTCHA
    if not account["captcha_passed"]:
        answer = context.user_data.get("captcha_answer")

        if not answer or text != answer:
            await start_captcha(update, context)
            return

        update_user(user_id, {
            "captcha_passed": True,
            "captcha_answer": None,
        })

        if account.get("referred_by"):
            register_referral(
                account["referred_by"],
                user_id
            )

        await update.message.reply_text(
            "✅ کپچا صحیح بود."
        )

        if not await require_join(update, context):
            return

        await update.message.reply_text(
            "به ربات خوش آمدی.",
            reply_markup=MENU
        )
        return

    # JOIN
    if text == "✅ عضو شدم":
        if not await require_join(update, context):
            return

        await update.message.reply_text(
            "عضویت تأیید شد.",
            reply_markup=MENU
        )
        return

    if not await require_join(update, context):
        return

    # BALANCE
    if text == "💰 موجودی":
        account = get_user(user_id)

        await update.message.reply_text(
            f"💰 موجودی: {account['balance']} TON\n"
            f"👥 تعداد رفرال: {account['referral_count']}",
            reply_markup=MENU
        )

    # REFERRAL
    elif text == "👥 رفرال‌گیری":
        me = await context.bot.get_me()

        link = (
            f"https://t.me/{me.username}"
            f"?start=ref_{user_id}"
        )

        await update.message.reply_text(
            f"👥 لینک دعوت اختصاصی:\n\n{link}\n\n"
            f"تعداد دعوت معتبر: {account['referral_count']}",
            reply_markup=MENU
        )

    # WITHDRAWAL
    elif text == "💎 برداشت TON":
        context.user_data["state"] = "withdraw_amount"

        await update.message.reply_text(
            "حداقل برداشت 0.2 TON است.\n"
            "مقدار موردنظر را وارد کن."
        )
        return

    # WITHDRAWAL AMOUNT
    elif context.user_data.get("state") == "withdraw_amount":
        try:
            amount = Decimal(text)

            if not amount.is_finite() or amount < Decimal("0.2"):
                raise ValueError()

        except (ValueError, InvalidOperation):
            await update.message.reply_text(
                "مقدار واردشده معتبر نیست. حداقل 0.2 TON."
            )
            return

        context.user_data["withdraw_amount"] = str(amount)
        context.user_data["state"] = "withdraw_wallet"

        await update.message.reply_text(
            "آدرس کیف پول TON خود را وارد کن."
        )
        return

    # WALLET
    elif context.user_data.get("state") == "withdraw_wallet":
        wallet = text.strip()

        if len(wallet) < 20 or len(wallet) > 100:
            await update.message.reply_text(
                "آدرس کیف پول معتبر به نظر نمی‌رسد."
            )
            return

        amount = context.user_data["withdraw_amount"]

        # ثبت درخواست برای بررسی ادمین
        db.table("withdrawals").insert({
            "telegram_id": user_id,
            "amount": amount,
            "wallet": wallet,
            "status": "pending",
        }).execute()

        context.user_data.clear()

        await update.message.reply_text(
            "درخواست شما برای بررسی ثبت شد.",
            reply_markup=MENU
        )


# =========================
# ERROR HANDLER
# =========================

async def error_handler(update, context):
    logger.exception(
        "Bot error",
        exc_info=context.error
    )


# =========================
# RUN
# =========================

def main():
    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            messages
        )
    )

    app.add_error_handler(error_handler)

    logger.info("Bot started")

    app.run_polling(
        drop_pending_updates=True
    )


if __name__ == "__main__":
    main()
