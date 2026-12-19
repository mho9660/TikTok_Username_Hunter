
import os
import re
import json
import time
import random
import sqlite3
import logging
import threading

from datetime import datetime, timezone
from urllib.parse import quote
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
from flask import Flask, jsonify


# ================= CONFIG =================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "hunter.db")

CHECK_DELAY = max(2, float(os.getenv("CHECK_DELAY_SECONDS", "3")))
CHECK_TIMEOUT = 12
BATCH_SIZE = 8
MAX_ATTEMPTS = 100

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)

log = logging.getLogger("TikTokHunter")

bot = telebot.TeleBot(BOT_TOKEN)
app = Flask(__name__)

# منع تشغيل أكثر من عملية توليد للمستخدم نفسه.
ACTIVE_GENERATIONS = set()
ACTIVE_GENERATIONS_LOCK = threading.Lock()

LETTERS = "abcdefghijklmnopqrstuvwxyz"
DIGITS = "0123456789"
SYMBOLS = "._"

CATEGORIES = {
    "letters": "حروف فقط",
    "digits": "أرقام فقط",
    "mixed": "حروف وأرقام",
    "symbols": "مع نقطة أو شرطة سفلية",
}

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)

REHYDRATION_RE = re.compile(
    r'<script[^>]+id=["\']__UNIVERSAL_DATA_FOR_REHYDRATION__["\'][^>]*>(.*?)</script>',
    re.S
)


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


def reserve_candidate(user_id, category, username):

    with connect_db() as conn:

        try:

            cur = conn.execute("""
                INSERT INTO candidates
                (username, category, status, user_id, created_at)
                VALUES (?, ?, 'checking', ?, ?)
            """, (
                username,
                category,
                user_id,
                datetime.now(timezone.utc).isoformat()
            ))

            conn.execute("""
                UPDATE stats
                SET generated = generated + 1
                WHERE user_id = ?
            """, (user_id,))

            return cur.lastrowid

        except sqlite3.IntegrityError:
            return None


# ================= TIKTOK CHECKER =================

def find_user_detail(data):

    if isinstance(data, dict):

        if isinstance(data.get("userInfo"), dict):
            return data

        for value in data.values():

            found = find_user_detail(value)

            if found is not None:
                return found

    elif isinstance(data, list):

        for value in data:

            found = find_user_detail(value)

            if found is not None:
                return found

    return None


def check_tiktok_username(username):
    """
    taken:
        الحساب ظهر في بيانات TikTok.

    candidate:
        TikTok أعاد حالة عدم العثور على الحساب.
        يحتاج تأكيداً داخل التطبيق.

    unknown:
        تعذر الفحص أو كانت النتيجة غير واضحة.
    """

    url = "https://www.tiktok.com/@" + quote(username, safe="")

    request = Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )

    try:

        with urlopen(request, timeout=CHECK_TIMEOUT) as response:
            page = response.read(4_000_000).decode(
                "utf-8",
                errors="replace"
            )

    except HTTPError as exc:

        log.warning(
            "TikTok HTTP error | username=%s | status=%s",
            username,
            exc.code
        )

        return "unknown"

    except (URLError, TimeoutError, OSError, ValueError):

        log.exception(
            "TikTok request failed | username=%s",
            username
        )

        return "unknown"

    match = REHYDRATION_RE.search(page)

    if not match:
        log.warning(
            "TikTok page has no rehydration data | username=%s",
            username
        )
        return "unknown"

    try:

        payload = json.loads(match.group(1))

    except (json.JSONDecodeError, TypeError):

        log.exception(
            "Could not parse TikTok response | username=%s",
            username
        )
        return "unknown"

    detail = find_user_detail(payload)

    if not isinstance(detail, dict):
        log.warning(
            "User detail not found | username=%s",
            username
        )
        return "unknown"

    user_info = detail.get("userInfo")

    if isinstance(user_info, dict):

        user = user_info.get("user")

        if isinstance(user, dict):

            if (
                user.get("id")
                or user.get("uid")
                or user.get("uniqueId")
            ):
                return "taken"

    status_code = detail.get("statusCode")

    try:
        status_code = int(status_code)
    except (TypeError, ValueError):
        return "unknown"

    # حالات عدم العثور على الملف الشخصي.
    # لا تعني ضمان إمكانية حجز الاسم.
    if status_code in (10202, 10221):
        return "candidate"

    return "unknown"


# ================= KEYBOARDS =================

def main_keyboard():

    kb = InlineKeyboardMarkup(row_width=2)

    kb.add(
        InlineKeyboardButton(
            "🔤 حروف فقط",
            callback_data="gen:letters"
        ),
        InlineKeyboardButton(
            "🔢 أرقام فقط",
            callback_data="gen:digits"
        )
    )

    kb.add(
        InlineKeyboardButton(
            "🔠 حروف وأرقام",
            callback_data="gen:mixed"
        ),
        InlineKeyboardButton(
            "✳️ نقطة أو _",
            callback_data="gen:symbols"
        )
    )

    kb.add(
        InlineKeyboardButton(
            "📊 إحصائياتي",
            callback_data="stats"
        ),
        InlineKeyboardButton(
            "📁 نتائجي",
            callback_data="saved"
        )
    )

    return kb


def candidate_keyboard(candidate_id, username):

    kb = InlineKeyboardMarkup(row_width=2)

    url = "https://www.tiktok.com/@" + quote(username, safe="")

    kb.add(
        InlineKeyboardButton(
            "🔎 جرّبه في TikTok",
            url=url
        )
    )

    kb.add(
        InlineKeyboardButton(
            "✅ TikTok أكد أنه متاح",
            callback_data=f"available:{candidate_id}"
        ),
        InlineKeyboardButton(
            "❌ غير متاح",
            callback_data=f"taken:{candidate_id}"
        )
    )

    return kb


# ================= BOT START =================

@bot.message_handler(commands=["start", "help"])
def start(message):

    text = (
        "👋 أهلاً بك في TikTok Username Hunter\n\n"
        "🎯 مولّد يوزرات تيك توك رباعية مع فحص مبدئي.\n\n"
        "المميزات:\n"
        "• استبعاد الحسابات التي تظهر في الفحص.\n"
        "• عرض الأسماء المرشحة فقط.\n"
        "• توليد حروف وأرقام ورموز.\n"
        "• حفظ النتائج المؤكدة.\n"
        "• إحصائيات خاصة بك.\n\n"
        "⚠️ الفحص الخارجي لا يضمن توفر الاسم.\n"
        "التأكيد النهائي يكون من داخل تطبيق TikTok.\n\n"
        "اختر نوع اليوزر:"
    )

    bot.send_message(
        message.chat.id,
        text,
        reply_markup=main_keyboard()
    )


# ================= GENERATION AND CHECKING =================

def update_candidate_status(candidate_id, status):

    with connect_db() as conn:

        conn.execute("""
            UPDATE candidates
            SET status = ?, checked_at = ?
            WHERE id = ?
        """, (
            status,
            datetime.now(timezone.utc).isoformat(),
            candidate_id
        ))


def send_batch(chat_id, user_id, category):

    log.info(
        "Generation started | user_id=%s | category=%s",
        user_id,
        category
    )

    ensure_user(user_id)

    found = []
    checked = 0
    taken = 0
    unknown = 0
    attempts = 0

    bot.send_message(
        chat_id,
        "⏳ جاري توليد اليوزرات وفحصها مبدئياً...\n"
        "قد يستغرق ذلك بعض الوقت."
    )

    while len(found) < BATCH_SIZE and attempts < MAX_ATTEMPTS:

        attempts += 1

        username = generate_username(category)

        candidate_id = reserve_candidate(
            user_id,
            category,
            username
        )

        if candidate_id is None:
            log.info(
                "Duplicate username skipped | username=%s",
                username
            )
            continue

        log.info(
            "Checking username | user_id=%s | username=%s | attempt=%s",
            user_id,
            username,
            attempts
        )

        result = check_tiktok_username(username)

        checked += 1

        log.info(
            "Check completed | username=%s | result=%s",
            username,
            result
        )

        if result == "taken":

            taken += 1

            update_candidate_status(
                candidate_id,
                "taken"
            )

            with connect_db() as conn:

                conn.execute("""
                    UPDATE stats
                    SET taken = taken + 1
                    WHERE user_id = ?
                """, (user_id,))

        elif result == "candidate":

            update_candidate_status(
                candidate_id,
                "candidate"
            )

            found.append(
                (candidate_id, username)
            )

        else:

            unknown += 1

            update_candidate_status(
                candidate_id,
                "unknown"
            )

        if len(found) < BATCH_SIZE:
            time.sleep(CHECK_DELAY)

    log.info(
        "Generation checks finished | user_id=%s | checked=%s | "
        "candidates=%s | taken=%s | unknown=%s | attempts=%s",
        user_id,
        checked,
        len(found),
        taken,
        unknown,
        attempts
    )

    if not found:

        bot.send_message(
            chat_id,
            "لم أعثر على أسماء مرشحة في هذه الدفعة.\n\n"
            "قد تكون الأسماء مستخدمة أو تعذر على TikTok "
            "إكمال الفحص.\n"
            "جرّب دفعة أخرى لاحقاً.",
            reply_markup=main_keyboard()
        )

        return

    bot.send_message(
        chat_id,
        f"🔎 نتائج الفحص:\n\n"
        f"🔍 تم فحص: {checked}\n"
        f"❌ حسابات تم استبعادها: {taken}\n"
        f"⚠️ تعذر فحصها: {unknown}\n"
        f"✅ أسماء مرشحة: {len(found)}\n\n"
        "هذه الأسماء لم يظهر لها حساب في الفحص المبدئي.\n"
        "تأكد من إمكانية حجزها داخل TikTok:"
    )

    for candidate_id, username in found:

        bot.send_message(
            chat_id,
            f"@{username}\n\n"
            "الحالة: مرشح للفحص النهائي.\n"
            "⚠️ لم يظهر له حساب عام، لكن هذا لا يضمن توفره.",
            reply_markup=candidate_keyboard(
                candidate_id,
                username
            )
        )


# ================= BACKGROUND GENERATION =================

def generation_worker(chat_id, user_id, category):

    log.info(
        "Generation worker started | user_id=%s | category=%s",
        user_id,
        category
    )

    try:

        send_batch(
            chat_id,
            user_id,
            category
        )

    except Exception:

        log.exception(
            "Generation worker failed | user_id=%s | category=%s",
            user_id,
            category
        )

        try:
            bot.send_message(
                chat_id,
                "حدث خطأ أثناء توليد اليوزرات وفحصها.\n"
                "راجع المحاولة بعد قليل."
            )

        except Exception:
            log.exception("Could not send generation error message")

    finally:

        with ACTIVE_GENERATIONS_LOCK:
            ACTIVE_GENERATIONS.discard(user_id)

        log.info(
            "Generation worker finished | user_id=%s | category=%s",
            user_id,
            category
        )


@bot.callback_query_handler(
    func=lambda call: call.data.startswith("gen:")
)
def generate_callback(call):

    category = call.data.split(":")[1]

    user_id = call.from_user.id
    chat_id = call.message.chat.id

    log.info(
        "Generation button pressed | user_id=%s | category=%s",
        user_id,
        category
    )

    if category not in CATEGORIES:

        bot.answer_callback_query(
            call.id,
            "اختيار غير صحيح"
        )

        return

    with ACTIVE_GENERATIONS_LOCK:

        if user_id in ACTIVE_GENERATIONS:
            already_running = True
        else:
            ACTIVE_GENERATIONS.add(user_id)
            already_running = False

    if already_running:

        bot.answer_callback_query(
            call.id,
            "لديك عملية فحص تعمل بالفعل"
        )

        return

    try:

        bot.answer_callback_query(
            call.id,
            "بدأ الفحص"
        )

        bot.send_message(
            chat_id,
            "⏳ بدأت عملية التوليد والفحص في الخلفية.\n"
            "سيصلك الرد عند اكتمال النتائج، ويمكنك استخدام البوت أثناء الفحص."
        )

        worker = threading.Thread(
            target=generation_worker,
            args=(chat_id, user_id, category),
            daemon=True,
            name=f"generation-{user_id}"
        )

        worker.start()

        log.info(
            "Generation thread launched | user_id=%s | category=%s",
            user_id,
            category
        )

    except Exception:

        with ACTIVE_GENERATIONS_LOCK:
            ACTIVE_GENERATIONS.discard(user_id)

        log.exception(
            "Could not launch generation thread | user_id=%s",
            user_id
        )

        raise


# ================= SAVE RESULTS =================

def save_result(call, status):

    try:

        candidate_id = int(
            call.data.split(":")[1]
        )

    except (IndexError, ValueError):

        bot.answer_callback_query(
            call.id,
            "طلب غير صالح"
        )

        return

    user_id = call.from_user.id

    ensure_user(user_id)

    with connect_db() as conn:

        row = conn.execute("""
            SELECT *
            FROM candidates
            WHERE id = ?
            AND user_id = ?
        """, (
            candidate_id,
            user_id
        )).fetchone()

        if not row:

            bot.answer_callback_query(
                call.id,
                "النتيجة غير موجودة"
            )

            return

        if row["status"] not in (
            "candidate",
            "unknown",
            "checking"
        ):

            bot.answer_callback_query(
                call.id,
                "تم تسجيل النتيجة سابقاً"
            )

            return

        conn.execute("""
            UPDATE candidates
            SET status = ?, checked_at = ?
            WHERE id = ?
        """, (
            status,
            datetime.now(timezone.utc).isoformat(),
            candidate_id
        ))

        column = (
            "available"
            if status == "available"
            else "taken"
        )

        conn.execute(
            f"""
            UPDATE stats
            SET {column} = {column} + 1
            WHERE user_id = ?
            """,
            (user_id,)
        )

    bot.answer_callback_query(
        call.id,
        "تم حفظ تأكيدك"
    )

    if status == "available":

        bot.send_message(
            call.message.chat.id,
            f"🎉 تم حفظ @{row['username']} "
            "ضمن الأسماء التي أكد تطبيق TikTok قبولها."
        )

    else:

        bot.send_message(
            call.message.chat.id,
            f"تم حفظ @{row['username']} على أنه غير متاح."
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

        row = conn.execute("""
            SELECT *
            FROM stats
            WHERE user_id = ?
        """, (user_id,)).fetchone()

    text = (
        "📊 إحصائياتك\n\n"
        f"🎲 إجمالي الأسماء المفحوصة: {row['generated']}\n"
        f"✅ أكد TikTok قبولها: {row['available']}\n"
        f"❌ أسماء غير متاحة: {row['taken']}"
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

    show_stats(
        call.message.chat.id,
        call.from_user.id
    )


# ================= SAVED RESULTS =================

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
        """, (
            call.from_user.id,
        )).fetchall()

    if not rows:

        bot.answer_callback_query(call.id)

        bot.send_message(
            call.message.chat.id,
            "لا توجد نتائج مؤكدة محفوظة حتى الآن."
        )

        return

    lines = ["📁 آخر نتائجك المؤكدة:"]

    for row in rows:

        if row["status"] == "available":
            label = "أكد TikTok قبولها"
        else:
            label = "غير متاح"

        lines.append(
            f"@{row['username']} — {label}"
        )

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

    return jsonify({
        "status": "healthy"
    })


# ================= START =================

init_db()


def run_bot():

    log.info("Telegram polling thread starting")

    while True:

        try:

            bot.infinity_polling(
                skip_pending=True,
                timeout=30,
                long_polling_timeout=30
            )

        except Exception:

            log.exception(
                "Telegram polling error"
            )

            time.sleep(5)


threading.Thread(
    target=run_bot,
    daemon=True,
    name="telegram-polling"
).start()

log.info("TikTok Username Hunter application initialized")
