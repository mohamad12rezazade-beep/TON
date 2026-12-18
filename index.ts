
import { createClient } from "npm:@supabase/supabase-js@2";

const db = createClient(
  Deno.env.get("SUPABASE_URL")!,
  Deno.env.get("SUPABASE_SERVICE_ROLE_KEY")!
);

const TOKEN = Deno.env.get("TELEGRAM_BOT_TOKEN")!;
const SECRET = Deno.env.get("WEBHOOK_SECRET")!;
const CHANNEL = "@gbp_ton";
const API = `https://api.telegram.org/bot${TOKEN}`;

async function tg(method: string, data: object) {
  const r = await fetch(`${API}/${method}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data)
  });
  return await r.json();
}

async function send(chat: number, text: string, keyboard?: object) {
  return tg("sendMessage", {
    chat_id: chat,
    text,
    reply_markup: keyboard
  });
}

const menu = {
  keyboard: [
    [
      { text: "💎 برداشت TON" },
      { text: "👥 رفرال‌گیری" }
    ],
    [
      { text: "💰 موجودی" }
    ]
  ],
  resize_keyboard: true
};

async function getUser(id: number) {
  const { data, error } = await db
    .from("users")
    .select("*")
    .eq("telegram_id", id)
    .maybeSingle();

  if (error) throw error;
  return data;
}

async function createCaptcha(id: number) {
  const a = Math.floor(Math.random() * 8) + 2;
  const b = Math.floor(Math.random() * 8) + 2;

  const { error } = await db
    .from("users")
    .update({ captcha_answer: String(a + b) })
    .eq("telegram_id", id);

  if (error) throw error;

  return `🔐 کپچا\n\nحاصل ${a} + ${b} چند می‌شود؟\nپاسخ را تایپ کن.`;
}

async function isMember(id: number) {
  const result = await tg("getChatMember", {
    chat_id: CHANNEL,
    user_id: id
  });

  return result.ok &&
    ["member", "administrator", "creator"]
      .includes(result.result.status);
}

async function requireJoin(id: number, chat: number) {
  if (await isMember(id)) return true;

  await send(
    chat,
    `برای استفاده از ربات باید عضو ${CHANNEL} شوی.`,
    {
      keyboard: [
        [{ text: "✅ عضو شدم" }]
      ],
      resize_keyboard: true
    }
  );

  return false;
}

async function finishRegistration(id: number, chat: number) {
  const user = await getUser(id);

  if (!user || !user.captcha_passed) return;

  if (!(await requireJoin(id, chat))) return;

  if (user.pending_referrer) {
    await db.rpc("add_referral", {
      p_referrer: user.pending_referrer,
      p_referred: id
    });

    await db.from("users")
      .update({ pending_referrer: null })
      .eq("telegram_id", id);
  }

  await send(
    chat,
    "✅ ورود شما تأیید شد.\nبه ربات خوش آمدید!",
    menu
  );
}

Deno.serve(async (req) => {
  if (req.method !== "POST") {
    return new Response("OK");
  }

  if (
    req.headers.get("X-Telegram-Bot-Api-Secret-Token")
    !== SECRET
  ) {
    return new Response("Unauthorized", {
      status: 401
    });
  }

  try {
    const update = await req.json();
    const msg = update.message;

    if (!msg?.from || !msg?.text) {
      return new Response("OK");
    }

    const id = Number(msg.from.id);
    const chat = Number(msg.chat.id);
    const text = msg.text.trim();

    let user = await getUser(id);

    if (text.startsWith("/start")) {
      const payload = text.split(/\s+/)[1] || "";

      if (!user) {
        const match = payload.match(/^ref_(\d+)$/);

        const referrer = match
          ? Number(match[1])
          : null;

        const { error } = await db.from("users").insert({
          telegram_id: id,
          username: msg.from.username || null,
          pending_referrer:
            referrer && referrer !== id
              ? referrer
              : null
        });

        if (error) throw error;
      }

      user = await getUser(id);

      if (!user.captcha_passed) {
        await send(chat, await createCaptcha(id));
        return new Response("OK");
      }

      await finishRegistration(id, chat);
      return new Response("OK");
    }

    if (!user) {
      await send(chat, "ابتدا /start را ارسال کن.");
      return new Response("OK");
    }

    if (!user.captcha_passed) {
      if (text !== String(user.captcha_answer)) {
        await send(
          chat,
          "❌ پاسخ اشتباه است.\n" +
          await createCaptcha(id)
        );
        return new Response("OK");
      }

      await db.from("users")
        .update({
          captcha_passed: true,
          captcha_answer: null
        })
        .eq("telegram_id", id);

      await finishRegistration(id, chat);
      return new Response("OK");
    }

    if (text === "✅ عضو شدم") {
      await finishRegistration(id, chat);
      return new Response("OK");
    }

    if (!(await requireJoin(id, chat))) {
      return new Response("OK");
    }

    if (text === "💰 موجودی") {
      user = await getUser(id);

      await send(
        chat,
        `👤 شناسه: ${id}\n` +
        `👥 دعوت‌های معتبر: ${user.referral_count}`,
        menu
      );
    }

    else if (text === "👥 رفرال‌گیری") {
      const me = await tg("getMe", {});

      if (!me.ok) throw new Error("getMe failed");

      const link =
        `https://t.me/${me.result.username}?start=ref_${id}`;

      await send(
        chat,
        `🔗 لینک اختصاصی شما:\n${link}\n\n` +
        `تعداد دعوت‌های معتبر: ${user.referral_count}`,
        menu
      );
    }

    else if (text === "💎 برداشت TON") {
      await send(
        chat,
        "بخش برداشت مالی هنوز فعال نیست.",
        menu
      );
    }

    else {
      await send(
        chat,
        "لطفاً از دکمه‌های منو استفاده کن.",
        menu
      );
    }

  } catch (error) {
    console.error(error);
  }

  return new Response("OK");
});
