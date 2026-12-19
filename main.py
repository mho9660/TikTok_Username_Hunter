
import os
import random
import sqlite3
import logging
import threading
from datetime import datetime, timezone
from urllib.parse import quote

import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
from flask import Flask, jsonify

# ================= CONFIG =================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "hunter.db")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("TikTokHunter")

bot = telebot.TeleBot(BOT_TOKEN)
app = Flask(__name__)

LETTERS = "abcdefghijklmnopqrstuvwxyz"
DIGITS = "0123456789"
SYMBOLS = "._"

CATEGORIES = {
    "letters": "حروف فقط",
    "digits": "أرقام فقط",
    "mixed": "حروف وأرقام",
    "symbols": "مع نقطة أو شرطة سفلية",
}

# ================= DATABASE =================

def connect_db():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with connect_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS candidates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                category TEXT NOT NULL,
                status TEXT DEFAULT 'generated',
                user_id INTEGER,
                created_at TEXT NOT NULL,
                checked_at TEXT
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS stats (
                user_id INTEGER PRIMARY KEY,
                generated INTEGER DEFAULT 0,
                available INTEGER DEFAULT 0,
                taken INTEGER DEFAULT 0
            )
        """)


def ensure_user(user_id):
    with connect_db() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO stats(user_id) VALUES (?)",
            (user_id,)
        )


# ================= GENERATOR =================

def generate_username(category):
    if category == "letters":
        return "".join(random.choices(LETTERS, k=4))

    if category == "digits":
        return "".join(random.choices(DIGITS, k=4))

    if category == "mixed":
        chars = LETTERS + DIGITS
        result = [
            random.choice(LETTERS),
            random.choice(DIGITS),
            random.choice(chars),
            random.choice(chars),
        ]
        random.shuffle(result)
        return "".join(result)

    if category == "symbols":
        chars = LETTERS + DIGITS
        result = [random.choice(chars) for _ in range(4)]
        result[random.choice([1, 2])] = random.choice(SYMBOLS)
        return "".join(result)

    raise ValueError("Invalid category")


def generate_batch(user_id, category, count=8):
    ensure_user(user_id)
    results = []
    attempts = 0

    with connect_db() as conn:
        while len(results) < count and attempts < 300:
            attempts += 1
            username = generate_username(category)

            try:
                cur = conn.execute("""
                    INSERT INTO candidates
                    (username, category, user_id, created_at)
                    VALUES (?, ?, ?, ?)
                """, (
                    username,
                    category,
                    user_id,
                    datetime.now(timezone.utc).isoformat()
                ))

                results.append((cur.lastrowid, username))

            except sqlite3.IntegrityError:
                continue

        conn.execute("""
            UPDATE stats
            SET generated = generated + ?
            WHERE user_id = ?
        """, (len(results), user_id))

    return results


# ================= KEYBOARDS =================

def main_keyboard():
    kb = InlineKeyboardMarkup(row_width=2)

    kb.add(
        InlineKeyboardButton("🔤 حروف فقط", callback_data="gen:letters"),
        InlineKeyboardButton("🔢 أرقام فقط", callback_data="gen:digits")
    )

    kb.add(
        InlineKeyboardButton("🔠 حروف وأرقام", callback_data="gen:mixed"),
        InlineKeyboardButton("✳️ نقطة أو _", callback_data="gen:symbols")
    )

    kb.add(
        InlineKeyboardButton("📊 إحصائياتي", callback_data="stats"),
        InlineKeyboardButton("📁 نتائجي", callback_data="saved")
    )

    return kb


def candidate_keyboard(candidate_id, username):
    kb = InlineKeyboardMarkup(row_width=2)

    url = "https://www.tiktok.com/@" + quote(username, safe="")

    kb.add(
        InlineKeyboardButton("🔎 فتح في TikTok", url=url)
    )

    kb.add(
        InlineKeyboardButton(
            "✅ تأكدت أنه متاح",
            callback_data=f"available:{candidate_id}"
        ),
        InlineKeyboardButton(
            "❌ مستخدم",
            callback_data=f"taken:{candidate_id}"
        )
    )

    return kb


# ================= BOT =================

@bot.message_handler(commands=["start", "help"])
def start(message):
    text = (
        "👋 أهلاً بك في TikTok Username Hunter\n\n"
        "🎯 مولّد يوزرات تيك توك رباعية.\n\n"
        "المميزات:\n"
        "• توليد حروف وأرقام.\n"
        "• توليد حروف فقط.\n"
        "• توليد أرقام فقط.\n"
        "• توليد أسماء تحتوي على نقطة أو _.\n"
        "• حفظ نتائج التحقق.\n"
        "• إحصائيات خاصة بك.\n\n"
        "اختر نوع اليوزر:"
    )

    bot.send_message(
        message.chat.id,
        text,
        reply_markup=main_keyboard()
    )


def send_batch(chat_id, user_id, category):
    results = generate_batch(user_id, category)

    if not results:
        bot.send_message(chat_id, "لم أتمكن من إنشاء مرشحين جدد.")
        return

    bot.send_message(
        chat_id,
        f"🎯 تم إنشاء {len(results)} يوزرات رباعية.\n"
        "افتح كل يوزر للتحقق منه."
    )

    for candidate_id, username in results:
        bot.send_message(
            chat_id,
            f"@{username}\n"
            "الحالة: لم يتم التحقق من التوفر",
            reply_markup=candidate_keyboard(
                candidate_id,
                username
            )
        )


@bot.callback_query_handler(
    func=lambda call: call.data.startswith("gen:")
)
def generate_callback(call):
    category = call.data.split(":")[1]

    if category not in CATEGORIES:
        bot.answer_callback_query(call.id, "اختيار غير صحيح")
        return

    bot.answer_callback_query(call.id, "جاري التوليد...")
    send_batch(
        call.message.chat.id,
        call.from_user.id,
        category
    )


# ================= RESULTS =================

def save_result(call, status):
    candidate_id = int(call.data.split(":")[1])
    user_id = call.from_user.id

    ensure_user(user_id)

    with connect_db() as conn:
        row = conn.execute(
            "SELECT * FROM candidates WHERE id = ?",
            (candidate_id,)
        ).fetchone()

        if not row:
            bot.answer_callback_query(call.id, "النتيجة غير موجودة")
            return

        if row["status"] != "generated":
            bot.answer_callback_query(call.id, "تم تسجيل النتيجة سابقاً")
            return

        conn.execute("""
            UPDATE candidates
            SET status = ?, user_id = ?, checked_at = ?
            WHERE id = ?
        """, (
            status,
            user_id,
            datetime.now(timezone.utc).isoformat(),
            candidate_id
        ))

        column = (
            "available"
            if status == "available"
            else "taken"
        )

        conn.execute(
            f"UPDATE stats SET {column} = {column} + 1 WHERE user_id = ?",
            (user_id,)
        )

    bot.answer_callback_query(call.id, "تم حفظ النتيجة")
    bot.send_message(
        call.message.chat.id,
        f"تم حفظ @{row['username']} بنجاح."
    )


@bot.callback_query_handler(
    func=lambda call: call.data.startswith("available:")
)
def available_callback(call):
    save_result(call, "available")


@bot.callback_query_handler(
    func=lambda call: call.data.startswith("taken:")
)
def taken_callback(call):
    save_result(call, "taken")


# ================= STATISTICS =================

def show_stats(chat_id, user_id):
    ensure_user(user_id)

    with connect_db() as conn:
        row = conn.execute(
            "SELECT * FROM stats WHERE user_id = ?",
            (user_id,)
        ).fetchone()

    text = (
        "📊 إحصائياتك\n\n"
        f"🎲 إجمالي المولد: {row['generated']}\n"
        f"✅ تأكدت من توفرها: {row['available']}\n"
        f"❌ تأكدت أنها مستخدمة: {row['taken']}"
    )

    bot.send_message(
        chat_id,
        text,
        reply_markup=main_keyboard()
    )


@bot.callback_query_handler(
    func=lambda call: call.data == "stats"
)
def stats_callback(call):
    bot.answer_callback_query(call.id)
    show_stats(call.message.chat.id, call.from_user.id)


@bot.callback_query_handler(
    func=lambda call: call.data == "saved"
)
def saved_callback(call):
    with connect_db() as conn:
        rows = conn.execute("""
            SELECT username, status
            FROM candidates
            WHERE user_id = ?
            AND status IN ('available', 'taken')
            ORDER BY checked_at DESC
            LIMIT 20
        """, (call.from_user.id,)).fetchall()

    if not rows:
        bot.answer_callback_query(call.id)
        bot.send_message(
            call.message.chat.id,
            "لا توجد نتائج محفوظة حتى الآن."
        )
        return

    lines = ["📁 آخر نتائجك:"]

    for row in rows:
        label = "متاح حسب تحققك" if row["status"] == "available" else "مستخدم"
        lines.append(f"@{row['username']} — {label}")

    bot.answer_callback_query(call.id)
    bot.send_message(
        call.message.chat.id,
        "\n".join(lines),
        reply_markup=main_keyboard()
    )


# ================= WEB SERVER =================

@app.route("/")
def home():
    return jsonify({
        "status": "online",
        "service": "TikTok Username Hunter"
    })


@app.route("/health")
def health():
    return jsonify({"status": "healthy"})


# ================= START =================

init_db()


def run_bot():
    while True:
        try:
            bot.infinity_polling(
                skip_pending=True,
                timeout=30,
                long_polling_timeout=30
            )
        except Exception:
            log.exception("Telegram polling error")
            import time
            time.sleep(5)


threading.Thread(
    target=run_bot,
    daemon=True
).start()

