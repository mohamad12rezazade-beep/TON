import os
import random
import logging
import traceback
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone

from psycopg2 import pool
from telegram import (
    Update,
    ReplyKeyboardMarkup,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ["BOT_TOKEN"]
DATABASE_URL = os.environ["DATABASE_URL"]

CHANNEL_USERNAME = "@gbnp_ton"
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
                    withdraw_amount NUMERIC(18, 9),
                    pending_referrer BIGINT
                );
            """)
            cur.execute("""
                ALTER TABLE users ADD COLUMN IF NOT EXISTS username TEXT;
                ALTER TABLE users ADD COLUMN IF NOT EXISTS balance NUMERIC(18, 9) NOT NULL DEFAULT 0;
                ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_count INTEGER NOT NULL DEFAULT 0;
                ALTER TABLE users ADD COLUMN IF NOT EXISTS referred_by BIGINT;
                ALTER TABLE users ADD COLUMN IF NOT EXISTS is_verified BOOLEAN NOT NULL DEFAULT FALSE;
                ALTER TABLE users ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
                ALTER TABLE user_states ADD COLUMN IF NOT EXISTS pending_referrer BIGINT;
            """)
            cur.execute("""
                DO $$
                BEGIN
                    IF EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'referrals' AND column_name = 'reward'
                    ) THEN
                        ALTER TABLE referrals ALTER COLUMN reward SET DEFAULT 0.015;
                        ALTER TABLE referrals ALTER COLUMN reward DROP NOT NULL;
                    END IF;
                END $$;
            """)
        conn.commit()
    finally:
        put_conn(conn)


def get_state(user_id: int):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT captcha_answer, captcha_pending, withdraw_step, withdraw_amount, pending_referrer "
                "FROM user_states WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
            if not row:
                return {"captcha_answer": None, "captcha_pending": False,
                        "withdraw_step": None, "withdraw_amount": None,
                        "pending_referrer": None}
            return {"captcha_answer": row[0], "captcha_pending": row[1],
                    "withdraw_step": row[2], "withdraw_amount": row[3],
                    "pending_referrer": row[4]}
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
            if kwargs:
                fields = [f"{k} = %s" for k in kwargs.keys()]
                values = list(kwargs.values()) + [user_id]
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
                "INSERT INTO users (user_id, username) VALUES (%s, %s) "
                "ON CONFLICT (user_id) DO UPDATE SET username = EXCLUDED.username",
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
                "SELECT user_id, username, balance, referral_count, is_verified, referred_by "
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
            cur.execute("UPDATE users SET is_verified = TRUE WHERE user_id = %s", (user_id,))
        conn.commit()
    finally:
        put_conn(conn)


def apply_referral(referrer_id: int, referred_id: int) -> tuple[bool, str]:
    if not referrer_id:
        return False, "no_referrer"
    if referrer_id == referred_id:
        return False, "self_referral"

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM users WHERE user_id = %s FOR UPDATE", (referrer_id,))
            if cur.fetchone() is None:
                logger.warning(f"[REF] referrer {referrer_id} not in users")
                return False, "referrer_not_found"

            cur.execute("SELECT referred_by FROM users WHERE user_id = %s FOR UPDATE", (referred_id,))
            row = cur.fetchone()
            if row is None:
                logger.warning(f"[REF] referred {referred_id} not in users")
                return False, "referred_not_found"
            if row[0] is not None:
                logger.info(f"[REF] referred {referred_id} already has referred_by={row[0]}")
                return False, "already_has_referrer"

            cur.execute("SELECT 1 FROM referrals WHERE referred_id = %s", (referred_id,))
            if cur.fetchone() is not None:
                logger.info(f"[REF] referred {referred_id} already in referrals")
                return False, "already_in_referrals"

            try:
                cur.execute(
                    "INSERT INTO referrals (referrer_id, referred_id, reward) VALUES (%s, %s, %s)",
                    (referrer_id, referred_id, REFERRAL_REWARD),
                )
            except Exception as e:
                logger.info(f"[REF] reward column issue: {e}, retrying without reward")
                conn.rollback()
                cur.execute("SELECT 1 FROM users WHERE user_id = %s FOR UPDATE", (referrer_id,))
                cur.fetchone()
                cur.execute("SELECT referred_by FROM users WHERE user_id = %s FOR UPDATE", (referred_id,))
                row = cur.fetchone()
                if row and row[0] is not None:
                    return False, "already_has_referrer"
                cur.execute(
                    "INSERT INTO referrals (referrer_id, referred_id) VALUES (%s, %s)",
                    (referrer_id, referred_id),
                )

            cur.execute(
                "UPDATE users SET balance = balance + %s, referral_count = referral_count + 1 WHERE user_id = %s",
                (REFERRAL_REWARD, referrer_id),
            )
            cur.execute(
                "INSERT INTO transactions (user_id, amount, tx_type, reference_id) VALUES (%s, %s, 'referral_reward', %s)",
                (referrer_id, REFERRAL_REWARD, referred_id),
            )
            cur.execute(
                "UPDATE users SET referred_by = %s WHERE user_id = %s",
                (referrer_id, referred_id),
            )
        conn.commit()
        logger.info(f"[REF] SUCCESS: {referrer_id} -> {referred_id}")
        return True, "ok"
    except Exception as e:
        conn.rollback()
        logger.error(f"[REF] DB error: {e}")
        return False, f"db_error:{e}"
    finally:
        put_conn(conn)


async def is_member_strict(bot, user_id: int) -> tuple[bool, str]:
    try:
        member = await bot.get_chat_member(CHANNEL_USERNAME, user_id)
        status = member.status
        logger.info(f"Membership STRICT: user={user_id} channel={CHANNEL_USERNAME} status={status}")
        if status in ("member", "administrator", "creator"):
            return True, f"ok:{status}"
        return False, f"not_member:{status}"
    except Exception as e:
        logger.error(f"Membership check FAILED: user={user_id} err={e}")
        return False, f"error:{str(e)[:80]}"


def main_menu_keyboard():
    return ReplyKeyboardMarkup(
        [["موجودی", "رفرال‌گیری"], ["برداشت تون"]],
        resize_keyboard=True,
    )


async def show_main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "✅ ورود موفق!\n\nمنوی اصلی:", reply_markup=main_menu_keyboard()
    )


async def ask_captcha(update: Update, context: ContextTypes.DEFAULT_TYPE):
    a = random.randint(1, 10)
    b = random.randint(1, 10)
    set_state(update.effective_user.id, captcha_answer=a + b, captcha_pending=True)
    await update.message.reply_text(
        f"🔐 برای ورود، پاسخ این جمع را وارد کنید:\n\n{a} + {b} = ?"
    )


def try_finalize_referral(user_id: int) -> str | None:
    st = get_state(user_id)
    pending = st.get("pending_referrer")
    if not pending:
        return None

    ok, msg = apply_referral(pending, user_id)
    logger.info(f"finalize_referral user={user_id} pending={pending} ok={ok} msg={msg}")

    if ok:
        set_state(user_id, pending_referrer=None)
        return "🎉 شما با موفقیت به عنوان زیرمجموعه ثبت شدید!"
    if msg in ("already_has_referrer", "already_in_referrals"):
        set_state(user_id, pending_referrer=None)
        return "ℹ️ شما قبلاً به عنوان زیرمجموعه ثبت شده‌اید."
    if msg == "self_referral":
        set_state(user_id, pending_referrer=None)
        return "⚠️ نمی‌توانید خودتان را دعوت کنید."
    return None


def join_keyboard() -> InlineKeyboardMarkup:
    channel_url = f"https://t.me/{CHANNEL_USERNAME.lstrip('@')}"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📢 عضویت در کانال", url=channel_url)],
        [InlineKeyboardButton("✅ عضو شدم، بررسی کن", callback_data="check_join")],
        [InlineKeyboardButton("✅ من عضو هستم، تأیید دستی", callback_data="force_join")],
    ])


async def send_join_prompt(target, context):
    text = (
        f"⚠️ برای استفاده از ربات، ابتدا باید عضو کانال {CHANNEL_USERNAME} شوید.\n\n"
        "👇 روی دکمه زیر بزنید تا وارد کانال شوید.\n"
        "بعد از عضویت، روی «✅ عضو شدم، بررسی کن» بزنید."
    )
    await target.reply_text(text, reply_markup=join_keyboard())


def is_dm_channel(update: Update) -> bool:
    """چک می‌کنه که آیا پیام از چت دایرکت مسیج کانال هست یا نه"""
    try:
        if update.message and update.message.chat:
            # chat.type برای چت خصوصی 'private' هست
            # چت دایرکت مسیج کانال type='channel' یا is_direct_messages داره
            chat_type = update.message.chat.type
            if chat_type != "private":
                return True
        return False
    except Exception:
        return False


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        # اگه پیام از چت دایرکت مسیج کانال بود، نادیده بگیر
        if update.message and update.message.chat and update.message.chat.type != "private":
            logger.info(f"Ignoring non-private chat: type={update.message.chat.type}")
            return

        user = update.effective_user
        ensure_user(user.id, user.username)

        args = context.args
        logger.info(f"/start user={user.id} args={args!r}")

        ref_msg = None
        if args:
            try:
                ref_id = int(args[0])
            except ValueError:
                ref_id = None
            if ref_id and ref_id != user.id:
                ok, msg = apply_referral(ref_id, user.id)
                logger.info(f"/start referral: ref={ref_id} user={user.id} ok={ok} msg={msg}")
                if ok:
                    ref_msg = "🎉 شما با موفقیت به عنوان زیرمجموعه ثبت شدید!"
                elif msg == "self_referral":
                    ref_msg = "⚠️ نمی‌توانید خودتان را دعوت کنید."
                elif msg == "already_has_referrer":
                    ref_msg = "ℹ️ شما قبلاً به عنوان زیرمجموعه ثبت شده‌اید."
                elif msg == "already_in_referrals":
                    ref_msg = "ℹ️ شما قبلاً ثبت شده‌اید."
                elif msg == "referrer_not_found":
                    ref_msg = "⚠️ لینک دعوت نامعتبر است."

        member_ok, member_info = await is_member_strict(context.bot, user.id)
        logger.info(f"/start member_strict: ok={member_ok} info={member_info}")
        if not member_ok:
            if ref_msg:
                await update.message.reply_text(ref_msg)
            await send_join_prompt(update.message, context)
            return

        row = get_user(user.id)
        if row and row[4]:
            set_state(user.id, captcha_pending=False, captcha_answer=None)
            if ref_msg:
                await update.message.reply_text(ref_msg)
            await show_main_menu(update, context)
            return

        if ref_msg:
            await update.message.reply_text(ref_msg)
        await ask_captcha(update, context)
    except Exception as e:
        logger.error(f"cmd_start error: {traceback.format_exc()}")
        if update.message and update.message.chat and update.message.chat.type == "private":
            try:
                await update.message.reply_text(f"❌ خطا: {str(e)[:200]}")
            except Exception:
                pass


async def handle_withdraw_step(update: Update, context: ContextTypes.DEFAULT_TYPE, state) -> bool:
    user = update.effective_user
    step = state["withdraw_step"]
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
        await update.message.reply_text("✅ حالا آدرس کیف پول TON را وارد کنید:")
        return True

    if step == "address":
        address = text
        if len(address) < 10:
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
                cur.execute("SELECT balance FROM users WHERE user_id = %s FOR UPDATE", (user.id,))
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
            logger.error(f"Withdraw DB error: {traceback.format_exc()}")
            await update.message.reply_text(f"❌ خطا در ثبت: {str(e)[:200]}")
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
                chat_id=CHANNEL_USERNAME, text=channel_msg, parse_mode="Markdown"
            )
        except Exception as e:
            logger.error(f"Channel send error: {e}")
            await update.message.reply_text(
                f"⚠️ درخواست {wid} ثبت شد اما ارسال به کانال با خطا مواجه شد: {str(e)[:100]}"
            )
            return True

        await update.message.reply_text(
            f"✅ درخواست برداشت شماره {wid} ثبت شد.\n"
            f"مبلغ {amount:.6f} TON از موجودی کسر شد.\nوضعیت: Pending"
        )
        return True

    return False


async def handle_all_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        # اگه پیام متنی نبود، نادیده بگیر
        if update.message is None or update.message.text is None:
            return

        # اگه پیام از چت دایرکت مسیج کانال بود، نادیده بگیر
        if update.message.chat and update.message.chat.type != "private":
            logger.info(f"Ignoring non-private chat message: type={update.message.chat.type}")
            return

        user = update.effective_user
        if user is None:
            return

        text = update.message.text.strip()
        logger.info(f"Message from {user.id}: {text!r}")

        state = get_state(user.id)

        if state["captcha_pending"]:
            try:
                ans = int(text)
            except ValueError:
                await update.message.reply_text("❌ لطفاً یک عدد وارد کنید.")
                return
            if ans != state["captcha_answer"]:
                await update.message.reply_text("❌ پاسخ اشتباه. دوباره تلاش کنید.")
                await ask_captcha(update, context)
                return

            set_state(user.id, captcha_pending=False, captcha_answer=None)

            member_ok, member_info = await is_member_strict(context.bot, user.id)
            logger.info(f"After captcha member_strict: ok={member_ok} info={member_info}")
            if not member_ok:
                await send_join_prompt(update.message, context)
                return

            set_verified(user.id)
            ref_msg = try_finalize_referral(user.id)
            if ref_msg:
                await update.message.reply_text(ref_msg)
            await show_main_menu(update, context)
            return

        member_ok, _ = await is_member_strict(context.bot, user.id)
        if not member_ok:
            await send_join_prompt(update.message, context)
            return

        # هر پیام: اگه pending_referrer داره، اعمال کن
        ref_msg = try_finalize_referral(user.id)
        if ref_msg:
            await update.message.reply_text(ref_msg)

        if state["withdraw_step"]:
            await handle_withdraw_step(update, context, state)
            return

        norm = text.replace("\u200c", "").replace(" ", "").replace("ي", "ی").replace("ك", "ک")

        if "موجودی" in norm:
            row = get_user(user.id)
            if not row:
                await update.message.reply_text("کاربر یافت نشد. /start را بزنید.")
                return
            await update.message.reply_text(
                f"💰 موجودی: {row[2]:.6f} TON\n👥 رفرال‌های معتبر: {row[3]}"
            )
            return

        if "رفرال" in norm:
            link = f"https://t.me/{context.bot.username}?start={user.id}"
            row = get_user(user.id)
            ref_count = row[3] if row else 0
            await update.message.reply_text(
                f"🔗 لینک دعوت اختصاصی شما:\n{link}\n\n"
                f"👥 تعداد دعوت‌های معتبر: {ref_count}\n"
                f"🎁 پاداش هر دعوت: {REFERRAL_REWARD} TON"
            )
            return

        if "برداشت" in norm or "تون" in norm:
            set_state(user.id, withdraw_step="amount", withdraw_amount=None)
            await update.message.reply_text(
                f"💸 حداقل برداشت: {MIN_WITHDRAW} TON\n\n"
                "لطفاً مبلغ مورد نظر را به TON وارد کنید (مثلاً 0.25):"
            )
            return

        await update.message.reply_text("لطفاً از دکمه‌های منو استفاده کنید یا /start را بزنید.")
    except Exception as e:
        logger.error(f"handle_all_messages error: {traceback.format_exc()}")
        try:
            if update.message and update.message.chat and update.message.chat.type == "private":
                await update.message.reply_text(f"❌ خطا: {str(e)[:200]}")
        except Exception:
            pass


async def handle_check_join(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    try:
        await query.answer()
    except Exception:
        pass

    user = query.from_user
    member_ok, member_info = await is_member_strict(context.bot, user.id)
    logger.info(f"Check join: user={user.id} ok={member_ok} info={member_info}")

    if not member_ok:
        try:
            await query.edit_message_text(
                f"❌ تلگرام می‌گه هنوز عضو کانال {CHANNEL_USERNAME} نیستید!\n\n"
                "اگر عضو نیستید، اول عضو شوید و بعد دوباره بررسی کنید.\n"
                "اگر مطمئنید عضو هستید، روی «✅ من عضو هستم، تأیید دستی» بزنید.",
                reply_markup=join_keyboard(),
            )
        except Exception:
            await query.message.reply_text(
                f"❌ تلگرام می‌گه هنوز عضو نیستید!",
                reply_markup=join_keyboard(),
            )
        return

    try:
        await query.edit_message_text("✅ عضویت تأیید شد!")
    except Exception:
        pass

    ref_msg = try_finalize_referral(user.id)
    if ref_msg:
        await query.message.reply_text(ref_msg)

    row = get_user(user.id)
    if row and row[4]:
        await query.message.reply_text(
            "✅ ورود موفق!\n\nمنوی اصلی:", reply_markup=main_menu_keyboard()
        )
    else:
        a = random.randint(1, 10)
        b = random.randint(1, 10)
        set_state(user.id, captcha_answer=a + b, captcha_pending=True)
        await query.message.reply_text(
            f"✅ عضویت تأیید شد!\n\n"
            f"🔐 برای ورود، پاسخ این جمع را وارد کنید:\n\n{a} + {b} = ?"
        )


async def handle_force_join(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    try:
        await query.answer()
    except Exception:
        pass

    user = query.from_user
    logger.info(f"Force join pressed by {user.id}")

    try:
        await query.edit_message_text("✅ عضویت شما به‌صورت دستی تأیید شد.")
    except Exception:
        pass

    set_verified(user.id)

    ref_msg = try_finalize_referral(user.id)
    if ref_msg:
        await query.message.reply_text(ref_msg)

    row = get_user(user.id)
    if row and row[4]:
        await query.message.reply_text(
            "✅ ورود موفق!\n\nمنوی اصلی:", reply_markup=main_menu_keyboard()
        )
    else:
        a = random.randint(1, 10)
        b = random.randint(1, 10)
        set_state(user.id, captcha_answer=a + b, captcha_pending=True)
        await query.message.reply_text(
            f"🔐 برای ورود، پاسخ این جمع را وارد کنید:\n\n{a} + {b} = ?"
        )


async def cmd_approve(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("用法: /approve <id>")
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
                await update.message.reply_text(f"وضعیت فعلی: {status}.")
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
        return
    finally:
        put_conn(conn)
    await update.message.reply_text(f"✅ درخواست {wid} تأیید شد.")


async def cmd_reject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("用法: /reject <id>")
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
                await update.message.reply_text(f"وضعیت فعلی: {status}.")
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
        return
    finally:
        put_conn(conn)
    await update.message.reply_text(f"✅ درخواست {wid} رد شد و مبلغ برگشت.")


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"🆔 {update.effective_user.id}")


async def cmd_diag(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    lines = [f"🔧 Diag for user {user.id}:", f"CHANNEL={CHANNEL_USERNAME}"]
    try:
        m = await context.bot.get_chat_member(CHANNEL_USERNAME, user.id)
        lines.append(f"get_chat_member: status={m.status}")
    except Exception as e:
        lines.append(f"get_chat_member ERROR: {str(e)[:150]}")
    try:
        chat = await context.bot.get_chat(CHANNEL_USERNAME)
        lines.append(f"get_chat: id={chat.id} type={chat.type} title={chat.title}")
    except Exception as e:
        lines.append(f"get_chat ERROR: {str(e)[:150]}")
    try:
        bot_m = await context.bot.get_chat_member(CHANNEL_USERNAME, context.bot.id)
        lines.append(f"bot member: status={bot_m.status}")
    except Exception as e:
        lines.append(f"bot member ERROR: {str(e)[:150]}")
    await update.message.reply_text("\n".join(lines))


async def cmd_test_ref(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not context.args:
        await update.message.reply_text("用法: /test_ref <referrer_id>")
        return
    try:
        ref_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("ID نامعتبر.")
        return
    ok, msg = apply_referral(ref_id, user.id)
    await update.message.reply_text(f"نتیجه: ok={ok}, msg={msg}")


async def error_handler(update, context):
    logger.error(f"Update error: {context.error}")
    logger.error(traceback.format_exc())


def main():
    init_db()
    logger.info(f"Bot starting... CHANNEL={CHANNEL_USERNAME}")

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("diag", cmd_diag))
    app.add_handler(CommandHandler("test_ref", cmd_test_ref))
    app.add_handler(CommandHandler("approve", cmd_approve))
    app.add_handler(CommandHandler("reject", cmd_reject))
    app.add_handler(CallbackQueryHandler(handle_check_join, pattern=r"^check_join$"))
    app.add_handler(CallbackQueryHandler(handle_force_join, pattern=r"^force_join$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_all_messages))
    app.add_error_handler(error_handler)

    logger.info("Bot is running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
