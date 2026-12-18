import os
import random
import logging
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone

from psycopg2 import pool
from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ["BOT_TOKEN"]
DATABASE_URL = os.environ["DATABASE_URL"]

CHANNEL_USERNAME = "@gbp_ton"
CHANNEL_ID = os.environ.get("CHANNEL_ID") or CHANNEL_USERNAME

REFERRAL_REWARD = Decimal("0.015")
MIN_WITHDRAW = Decimal("0.2")

db_pool = pool.SimpleConnectionPool(1, 5, DATABASE_URL)


def get_conn():
    return db_pool.getconn()


def put_conn(conn):
    db_pool.putconn(conn)


def init_db():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id BIGINT PRIMARY KEY,
                    username TEXT,
                    balance NUMERIC(18, 9) NOT NULL DEFAULT 0,
                    referral_count INTEGER NOT NULL DEFAULT 0,
                    referred_by BIGINT,
                    is_verified BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                CREATE TABLE IF NOT EXISTS referrals (
                    id BIGSERIAL PRIMARY KEY,
                    referrer_id BIGINT NOT NULL,
                    referred_id BIGINT NOT NULL UNIQUE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    CONSTRAINT no_self_referral CHECK (referrer_id <> referred_id)
                );
                CREATE TABLE IF NOT EXISTS withdrawals (
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    amount NUMERIC(18, 9) NOT NULL,
                    wallet_address TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'Pending',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    CONSTRAINT positive_amount CHECK (amount > 0)
                );
                CREATE TABLE IF NOT EXISTS transactions (
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    amount NUMERIC(18, 9) NOT NULL,
                    tx_type TEXT NOT NULL,
                    reference_id BIGINT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                CREATE TABLE IF NOT EXISTS user_states (
                    user_id BIGINT PRIMARY KEY,
                    captcha_answer INTEGER,
                    captcha_pending BOOLEAN DEFAULT FALSE,
                    withdraw_step TEXT,
                    withdraw_amount NUMERIC(18, 9)
                );
            """)
            # اگر جدول users قبلاً بدون ستون is_verified ساخته شده، اضافه‌اش کن
            cur.execute("""
                ALTER TABLE users ADD COLUMN IF NOT EXISTS is_verified BOOLEAN NOT NULL DEFAULT FALSE;
            """)
        conn.commit()
    finally:
        put_conn(conn)


def get_state(user_id: int):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT captcha_answer, captcha_pending, withdraw_step, withdraw_amount "
                "FROM user_states WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
            if not row:
                return {
                    "captcha_answer": None,
                    "captcha_pending": False,
                    "withdraw_step": None,
                    "withdraw_amount": None,
                }
            return {
                "captcha_answer": row[0],
                "captcha_pending": row[1],
                "withdraw_step": row[2],
                "withdraw_amount": row[3],
            }
    finally:
        put_conn(conn)


def set_state(user_id: int, **kwargs):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO user_states (user_id) VALUES (%s) "
                "ON CONFLICT (user_id) DO NOTHING",
                (user_id,),
            )
            fields = []
            values = []
            for k, v in kwargs.items():
                fields.append(f"{k} = %s")
                values.append(v)
            values.append(user_id)
            cur.execute(
                f"UPDATE user_states SET {', '.join(fields)} WHERE user_id = %s",
                values,
            )
        conn.commit()
    finally:
        put_conn(conn)


def ensure_user(user_id: int, username: str | None):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users (user_id, username) VALUES (%s, %s)
                ON CONFLICT (user_id) DO UPDATE SET username = EXCLUDED.username
                """,
                (user_id, username),
            )
        conn.commit()
    finally:
        put_conn(conn)


def get_user(user_id: int):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT user_id, username, balance, referral_count, is_verified "
                "FROM users WHERE user_id = %s",
                (user_id,),
            )
            return cur.fetchone()
    finally:
        put_conn(conn)


def set_verified(user_id: int):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE users SET is_verified = TRUE WHERE user_id = %s",
                (user_id,),
            )
        conn.commit()
    finally:
        put_conn(conn)


def is_member(bot, user_id: int) -> bool:
    target = CHANNEL_ID
    try:
        member = bot.get_chat_member(target, user_id)
        logger.info(f"Membership check: user={user_id}, chat={target}, status={member.status}")
        return member.status in ("member", "administrator", "creator")
    except Exception as e:
        logger.error(f"❌ Membership check FAILED for user {user_id} on {target}: {e}")
        return True


def make_captcha():
    a = random.randint(1, 10)
    b = random.randint(1, 10)
    return a, b, a + b


async def ask_captcha(update: Update, context: ContextTypes.DEFAULT_TYPE):
    a, b, answer = make_captcha()
    set_state(update.effective_user.id, captcha_answer=answer, captcha_pending=True)
    await update.message.reply_text(
        f"🔐 برای ورود، پاسخ این جمع را وارد کنید:\n\n{a} + {b} = ?"
    )


def main_menu_keyboard():
    return ReplyKeyboardMarkup(
        [["موجودی", "رفرال‌گیری"], ["برداشت تون"]], resize_keyboard=True
    )


async def show_main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "✅ ورود موفق!\n\nمنوی اصلی:", reply_markup=main_menu_keyboard()
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    ensure_user(user.id, user.username)

    # پردازش رفرال
    args = context.args
    if args:
        try:
            referrer_id = int(args[0])
        except ValueError:
            referrer_id = None
        if referrer_id and referrer_id != user.id:
            conn = get_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM referrals WHERE referred_id = %s", (user.id,))
                    if cur.fetchone() is None:
                        cur.execute("SELECT 1 FROM users WHERE user_id = %s", (referrer_id,))
                        if cur.fetchone() is not None:
                            cur.execute(
                                "INSERT INTO referrals (referrer_id, referred_id) VALUES (%s, %s)",
                                (referrer_id, user.id),
                            )
                            cur.execute(
                                "UPDATE users SET balance = balance + %s, referral_count = referral_count + 1 WHERE user_id = %s",
                                (REFERRAL_REWARD, referrer_id),
                            )
                            cur.execute(
                                "INSERT INTO transactions (user_id, amount, tx_type, reference_id) VALUES (%s, %s, 'referral_reward', %s)",
                                (referrer_id, REFERRAL_REWARD, user.id),
                            )
                            cur.execute(
                                "UPDATE users SET referred_by = %s WHERE user_id = %s",
                                (referrer_id, user.id),
                            )
                conn.commit()
            except Exception as e:
                conn.rollback()
                logger.error(f"Referral error: {e}")
            finally:
                put_conn(conn)

    if not is_member(context.bot, user.id):
        await update.message.reply_text(
            f"⚠️ برای استفاده از ربات، ابتدا عضو کانال {CHANNEL_USERNAME} شوید.\n"
            "سپس دوباره /start را بزنید."
        )
        return

    # بررسی آیا کاربر قبلاً کپچا را حل کرده است
    row = get_user(user.id)
    if row and row[4]:  # is_verified == True
        # کاربر قبلاً تأیید شده — مستقیم منو
        set_state(user.id, captcha_pending=False, captcha_answer=None)
        await show_main_menu(update, context)
        return

    # کاربر جدید یا تأیید نشده — کپچا
    await ask_captcha(update, context)


async def btn_balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    state = get_state(user.id)
    if state["captcha_pending"]:
        await update.message.reply_text("ابتدا کپچا را حل کنید. /start")
        return
    try:
        row = get_user(user.id)
        if not row:
            await update.message.reply_text("کاربر یافت نشد. /start را بزنید.")
            return
        await update.message.reply_text(
            f"💰 موجودی: {row[2]:.6f} TON\n👥 رفرال‌های معتبر: {row[3]}"
        )
    except Exception as e:
        logger.error(f"Balance error: {e}")
        await update.message.reply_text("❌ خطا در دریافت موجودی.")


async def btn_referral(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    state = get_state(user.id)
    if state["captcha_pending"]:
        await update.message.reply_text("ابتدا کپچا را حل کنید. /start")
        return
    try:
        link = f"https://t.me/{context.bot.username}?start={user.id}"
        row = get_user(user.id)
        ref_count = row[3] if row else 0
        await update.message.reply_text(
            f"🔗 لینک دعوت اختصاصی شما:\n{link}\n\n"
            f"👥 تعداد دعوت‌های معتبر: {ref_count}\n"
            f"🎁 پاداش هر دعوت: {REFERRAL_REWARD} TON"
        )
    except Exception as e:
        logger.error(f"Referral error: {e}")
        await update.message.reply_text("❌ خطا در دریافت لینک رفرال.")


async def btn_withdraw(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    state = get_state(user.id)
    if state["captcha_pending"]:
        await update.message.reply_text("ابتدا کپچا را حل کنید. /start")
        return
    try:
        set_state(user.id, withdraw_step="amount", withdraw_amount=None)
        await update.message.reply_text(
            f"💸 حداقل برداشت: {MIN_WITHDRAW} TON\n\n"
            "لطفاً مبلغ مورد نظر را به TON وارد کنید (مثلاً 0.25):"
        )
    except Exception as e:
        logger.error(f"Withdraw start error: {e}")
        await update.message.reply_text("❌ خطا در شروع برداشت.")


async def handle_withdraw(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    state = get_state(user.id)
    step = state["withdraw_step"]
    if not step:
        return False

    text = update.message.text.strip()

    if step == "amount":
        try:
            amount = Decimal(text)
        except InvalidOperation:
            await update.message.reply_text("❌ مبلغ نامعتبر. لطفاً عدد وارد کنید.")
            return True
        if amount < MIN_WITHDRAW:
            await update.message.reply_text(f"❌ حداقل برداشت {MIN_WITHDRAW} TON است.")
            return True
        set_state(user.id, withdraw_amount=amount, withdraw_step="address")
        await update.message.reply_text("✅ مبلغ ثبت شد. حالا آدرس کیف پول TON را وارد کنید:")
        return True

    if step == "address":
        address = text.strip()
        if not address or len(address) < 10:
            await update.message.reply_text("❌ آدرس کیف پول نامعتبر است.")
            return True
        amount = state["withdraw_amount"]
        set_state(user.id, withdraw_step=None, withdraw_amount=None)
        if not amount:
            await update.message.reply_text("خطا. دوباره تلاش کنید.")
            return True

        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT balance FROM users WHERE user_id = %s FOR UPDATE",
                    (user.id,),
                )
                row = cur.fetchone()
                if not row:
                    await update.message.reply_text("کاربر یافت نشد.")
                    return True
                if row[0] < amount:
                    await update.message.reply_text(
                        f"❌ موجودی کافی نیست.\nموجودی شما: {row[0]:.6f} TON"
                    )
                    return True
                cur.execute(
                    "UPDATE users SET balance = balance - %s WHERE user_id = %s",
                    (amount, user.id),
                )
                cur.execute(
                    "INSERT INTO withdrawals (user_id, amount, wallet_address, status) "
                    "VALUES (%s, %s, %s, 'Pending') RETURNING id",
                    (user.id, amount, address),
                )
                wid = cur.fetchone()[0]
                cur.execute(
                    "INSERT INTO transactions (user_id, amount, tx_type, reference_id) "
                    "VALUES (%s, %s, 'withdrawal_request', %s)",
                    (user.id, -amount, wid),
                )
            conn.commit()
        except Exception as e:
            conn.rollback()
            logger.error(f"Withdrawal DB error: {e}")
            await update.message.reply_text("❌ خطا در ثبت درخواست.")
            return True
        finally:
            put_conn(conn)

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        username_display = f"@{user.username}" if user.username else "بدون نام کاربری"
        channel_msg = (
            f"📋 درخواست برداشت جدید\n\n"
            f"🆔 شماره درخواست: {wid}\n"
            f"👤 شناسه کاربر: {user.id}\n"
            f"📛 نام کاربری: {username_display}\n"
            f"💵 مبلغ: {amount:.6f} TON\n"
            f"📬 آدرس کیف پول:\n`{address}`\n"
            f"🕐 تاریخ ثبت: {now_str}\n"
            f"📌 وضعیت: Pending"
        )
        try:
            await context.bot.send_message(
                chat_id=CHANNEL_ID, text=channel_msg, parse_mode="Markdown"
            )
        except Exception as e:
            logger.error(f"Channel send failed: {e}")
            await update.message.reply_text(
                f"⚠️ درخواست {wid} ثبت شد اما ارسال به کانال با خطا مواجه شد."
            )
            return True

        await update.message.reply_text(
            f"✅ درخواست برداشت شماره {wid} ثبت شد.\n"
            f"مبلغ {amount:.6f} TON از موجودی کسر شد.\nوضعیت: Pending"
        )
        return True

    return False


async def cmd_approve(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("用法: /approve <شماره درخواست>")
        return
    try:
        wid = int(context.args[0])
    except ValueError:
        await update.message.reply_text("شماره نامعتبر.")
        return

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, user_id, amount FROM withdrawals WHERE id = %s FOR UPDATE",
                (wid,),
            )
            row = cur.fetchone()
            if not row:
                await update.message.reply_text("درخواست یافت نشد.")
                return
            status, user_id, amount = row
            if status != "Pending":
                await update.message.reply_text(f"وضعیت فعلی: {status}. قابل تغییر نیست.")
                return
            cur.execute(
                "UPDATE withdrawals SET status = 'Approved', updated_at = NOW() WHERE id = %s",
                (wid,),
            )
            cur.execute(
                "INSERT INTO transactions (user_id, amount, tx_type, reference_id) "
                "VALUES (%s, %s, 'withdrawal_approved', %s)",
                (user_id, -amount, wid),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logger.error(f"Approve error: {e}")
        await update.message.reply_text("خطا در تأیید.")
        return
    finally:
        put_conn(conn)

    await update.message.reply_text(
        f"✅ درخواست {wid} تأیید شد. وضعیت: Approved.\n"
        "⚠️ انتقال واقعی TON باید دستی انجام شود."
    )


async def cmd_reject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("用法: /reject <شماره درخواست>")
        return
    try:
        wid = int(context.args[0])
    except ValueError:
        await update.message.reply_text("شماره نامعتبر.")
        return

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, user_id, amount FROM withdrawals WHERE id = %s FOR UPDATE",
                (wid,),
            )
            row = cur.fetchone()
            if not row:
                await update.message.reply_text("درخواست یافت نشد.")
                return
            status, user_id, amount = row
            if status != "Pending":
                await update.message.reply_text(f"وضعیت فعلی: {status}. قابل تغییر نیست.")
                return
            cur.execute(
                "UPDATE users SET balance = balance + %s WHERE user_id = %s",
                (amount, user_id),
            )
            cur.execute(
                "UPDATE withdrawals SET status = 'Rejected', updated_at = NOW() WHERE id = %s",
                (wid,),
            )
            cur.execute(
                "INSERT INTO transactions (user_id, amount, tx_type, reference_id) "
                "VALUES (%s, %s, 'withdrawal_rejected', %s)",
                (user_id, amount, wid),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logger.error(f"Reject error: {e}")
        await update.message.reply_text("خطا در رد درخواست.")
        return
    finally:
        put_conn(conn)

    await update.message.reply_text(
        f"✅ درخواست {wid} رد شد و مبلغ به موجودی کاربر برگشت."
    )


async def handle_free_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    try:
        state = get_state(user.id)
    except Exception as e:
        logger.error(f"get_state error: {e}")
        await update.message.reply_text("❌ خطا در دیتابیس.")
        return

    if state["captcha_pending"]:
        try:
            ans = int(update.message.text.strip())
        except ValueError:
            await update.message.reply_text("❌ لطفاً یک عدد وارد کنید.")
            return
        if ans != state["captcha_answer"]:
            await update.message.reply_text("❌ پاسخ اشتباه. دوباره تلاش کنید.")
            await ask_captcha(update, context)
            return
        # کپچا درست — ذخیره تأیید
        set_state(user.id, captcha_pending=False, captcha_answer=None)
        set_verified(user.id)
        if not is_member(context.bot, user.id):
            await update.message.reply_text(
                f"⚠️ ابتدا عضو {CHANNEL_USERNAME} شوید، سپس /start را بزنید."
            )
            return
        ensure_user(user.id, user.username)
        await show_main_menu(update, context)
        return

    if state["withdraw_step"]:
        await handle_withdraw(update, context)
        return

    await update.message.reply_text("لطفاً از دکمه‌های منو استفاده کنید یا /start را بزنید.")


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"🆔 Your ID: {update.effective_user.id}")


def main():
    init_db()
    logger.info(f"Database initialized. Starting bot... CHANNEL_ID={CHANNEL_ID}")

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("approve", cmd_approve))
    app.add_handler(CommandHandler("reject", cmd_reject))

    app.add_handler(MessageHandler(filters.Regex(r"^موجودی$"), btn_balance))
    app.add_handler(MessageHandler(filters.Regex(r"^رفرال‌گیری$"), btn_referral))
    app.add_handler(MessageHandler(filters.Regex(r"^برداشت تون$"), btn_withdraw))

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_free_text))

    logger.info("Bot is running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
