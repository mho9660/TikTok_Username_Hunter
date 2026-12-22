
import os
import re
import json
import time
import random
import logging
import threading
import hashlib
import hmac

from datetime import datetime, timezone
from urllib.parse import quote
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

import requests
import psycopg
from psycopg.rows import dict_row
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
from flask import Flask, jsonify, request, abort


# ================= CONFIG =================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")

WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()

if not WEBHOOK_SECRET and BOT_TOKEN:
    WEBHOOK_SECRET = hashlib.sha256(
        BOT_TOKEN.encode("utf-8")
    ).hexdigest()

WEBHOOK_PATH = "/telegram/webhook"

CHECK_DELAY = max(2, float(os.getenv("CHECK_DELAY_SECONDS", "3")))
CHECK_TIMEOUT = 12

BATCH_SIZE = 8
MAX_ATTEMPTS = 250

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is missing")

if not WEBHOOK_SECRET or not re.fullmatch(
    r"[A-Za-z0-9_-]{1,256}", WEBHOOK_SECRET
):
    raise RuntimeError(
        "WEBHOOK_SECRET must contain only A-Z, a-z, 0-9, _ or -"
    )


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)

log = logging.getLogger("TikTokHunter")

# Diagnostic change: process Telegram updates synchronously.
bot = telebot.TeleBot(BOT_TOKEN, threaded=False)

app = Flask(__name__)

ACTIVE_GENERATIONS = set()
ACTIVE_GENERATIONS_LOCK = threading.Lock()

WEBHOOK_SETUP_LOCK = threading.Lock()
WEBHOOK_CONFIGURED = False


# ================= TELEGRAM RELIABLE SENDING =================

def send_message_with_retry(chat_id, text, **kwargs):
    """Retry temporary Telegram delivery failures."""

    max_retries = 4
    last_error = None

    for attempt in range(max_retries):
        try:
            return bot.send_message(chat_id, text, **kwargs)

        except requests.exceptions.RequestException as exc:
            last_error = exc

        except (ConnectionError, TimeoutError, OSError) as exc:
            last_error = exc

        except telebot.apihelper.ApiTelegramException as exc:
            error_code = getattr(exc, "error_code", None)

            if error_code is not None and error_code != 429 and error_code < 500:
                raise

            last_error = exc

        if attempt < max_retries - 1:
            delay = min(2 ** (attempt + 1), 8)

            log.warning(
                "Telegram send failed | retry=%s/%s | wait=%ss | error=%s",
                attempt + 1,
                max_retries,
                delay,
                last_error
            )

            time.sleep(delay)

    log.error(
        "Telegram message delivery failed after %s attempts | error=%s",
        max_retries,
        last_error
    )

    if last_error:
        raise last_error

    raise RuntimeError("Telegram message delivery failed")


# ================= WEBHOOK SETUP =================

def configure_webhook():
    """
    Configure Telegram webhook once per application process.
    No getUpdates/polling connection is started.
    """

    global WEBHOOK_CONFIGURED

    if not RENDER_EXTERNAL_URL:
        log.warning(
            "RENDER_EXTERNAL_URL is missing; webhook was not configured. "
            "Set it to the public Render service URL."
        )
        return False

    with WEBHOOK_SETUP_LOCK:

        if WEBHOOK_CONFIGURED:
            return True

        webhook_url = RENDER_EXTERNAL_URL + WEBHOOK_PATH

        for attempt in range(4):

            try:
                result = bot.set_webhook(
                    url=webhook_url,
                    secret_token=WEBHOOK_SECRET,
                    drop_pending_updates=True,
                    allowed_updates=["message", "callback_query"]
                )

                if result:
                    WEBHOOK_CONFIGURED = True

                    log.info(
                        "Telegram webhook configured | url=%s",
                        webhook_url
                    )

                    return True

                log.error("Telegram set_webhook returned False")

            except Exception:
                log.exception(
                    "Telegram webhook setup failed | attempt=%s/4",
                    attempt + 1
                )

            if attempt < 3:
                time.sleep(min(2 ** (attempt + 1), 8))

        return False


# ================= USERNAME SETTINGS =================

LETTERS = "abcdefghijklmnopqrstuvwxyz"
DIGITS = "0123456789"
SYMBOLS = "._"

CATEGORIES = {
    "letters": "حروف فقط",
    "digits": "أرقام فقط",
    "mixed": "حروف وأرقام",
    "symbols": "حروف وأرقام مع نقطة أو _",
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

    if not DATABASE_URL:
        raise RuntimeError(
            "DATABASE_URL is missing; configure Supabase PostgreSQL in Render"
        )

    return psycopg.connect(
        DATABASE_URL,
        row_factory=dict_row,
        connect_timeout=15
    )


def init_db():

    with connect_db() as conn:

        conn.execute("""
            CREATE TABLE IF NOT EXISTS candidates (
                id BIGSERIAL PRIMARY KEY,
                username TEXT UNIQUE NOT NULL,
                category TEXT NOT NULL,
                status TEXT DEFAULT 'generated',
                user_id BIGINT,
                created_at TEXT NOT NULL,
                checked_at TEXT,
                job_id BIGINT
            )
        """)

        conn.execute("""
            ALTER TABLE candidates
            ADD COLUMN IF NOT EXISTS job_id BIGINT
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS stats (
                user_id BIGINT PRIMARY KEY,
                generated BIGINT DEFAULT 0,
                available BIGINT DEFAULT 0,
                taken BIGINT DEFAULT 0
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS generation_jobs (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                chat_id BIGINT NOT NULL,
                category TEXT NOT NULL,
                length INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                attempts INTEGER NOT NULL DEFAULT 0,
                checked INTEGER NOT NULL DEFAULT 0,
                taken INTEGER NOT NULL DEFAULT 0,
                unknown INTEGER NOT NULL DEFAULT 0,
                found INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_candidates_job_status
            ON candidates(job_id, status)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_jobs_status
            ON generation_jobs(status)
        """)


def ensure_user(user_id):

    with connect_db() as conn:

        conn.execute(
            """
            INSERT INTO stats(user_id)
            VALUES (%s)
            ON CONFLICT (user_id) DO NOTHING
            """,
            (user_id,)
        )


def create_generation_job(chat_id, user_id, category, length):

    with connect_db() as conn:

        row = conn.execute(
            """
            INSERT INTO generation_jobs
            (user_id, chat_id, category, length, status)
            VALUES (%s, %s, %s, %s, 'queued')
            RETURNING id
            """,
            (user_id, chat_id, category, length)
        ).fetchone()

        return row["id"]


def update_job_progress(job_id, **values):

    allowed = {
        "attempts",
        "checked",
        "taken",
        "unknown",
        "found",
        "status"
    }

    fields = [
        (key, value)
        for key, value in values.items()
        if key in allowed
    ]

    if not fields:
        return

    assignments = ", ".join(
        f"{key} = %s"
        for key, _ in fields
    )

    params = [
        value
        for _, value in fields
    ]

    params.append(job_id)

    with connect_db() as conn:

        conn.execute(
            f"""
            UPDATE generation_jobs
            SET {assignments}, updated_at = NOW()
            WHERE id = %s
            """,
            params
        )


def get_job(job_id):

    with connect_db() as conn:

        return conn.execute(
            "SELECT * FROM generation_jobs WHERE id = %s",
            (job_id,)
        ).fetchone()


def get_job_candidates(job_id):

    with connect_db() as conn:

        return conn.execute(
            """
            SELECT id, username
            FROM candidates
            WHERE job_id = %s
            AND status = 'candidate'
            ORDER BY id
            """,
            (job_id,)
        ).fetchall()


# ================= GENERATOR =================

def generate_username(category, length):

    if length not in (3, 4):
        raise ValueError("Invalid username length")

    if category == "letters":
        return "".join(random.choices(LETTERS, k=length))

    if category == "digits":
        return "".join(random.choices(DIGITS, k=length))

    if category == "mixed":

        chars = LETTERS + DIGITS

        return "".join(
            random.choices(chars, k=length)
        )

    if category == "symbols":

        chars = LETTERS + DIGITS

        result = [
            random.choice(chars)
            for _ in range(length)
        ]

        position = random.randint(1, length - 2)

        result[position] = random.choice(SYMBOLS)

        return "".join(result)

    raise ValueError("Invalid category")


def reserve_candidate(user_id, category, username, job_id):

    with connect_db() as conn:

        row = conn.execute(
            """
            INSERT INTO candidates
            (username, category, status, user_id, created_at, job_id)
            VALUES (%s, %s, 'checking', %s, %s, %s)
            ON CONFLICT (username) DO NOTHING
            RETURNING id
            """,
            (
                username,
                category,
                user_id,
                datetime.now(timezone.utc).isoformat(),
                job_id
            )
        ).fetchone()

        if row is None:
            return None

        conn.execute(
            """
            UPDATE stats
            SET generated = generated + 1
            WHERE user_id = %s
            """,
            (user_id,)
        )

        return row["id"]


# ================= TIKTOK DATA PARSER =================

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


# ================= TIKTOK CHECKER =================

def check_tiktok_username(username):
    """
    taken: uniqueId matches the requested username.
    candidate: TikTok returned a known not-found status code.
    unknown: response was unclear or request failed.
    """

    url = "https://www.tiktok.com/@" + quote(
        username,
        safe=""
    )

    request_obj = Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )

    try:

        with urlopen(
            request_obj,
            timeout=CHECK_TIMEOUT
        ) as response:

            http_status = response.status

            page = response.read(
                4_000_000
            ).decode(
                "utf-8",
                errors="replace"
            )

        log.info(
            "TikTok response received | username=%s | HTTP=%s | bytes=%s",
            username,
            http_status,
            len(page)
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

            user_id = user.get("id") or user.get("uid")
            unique_id = user.get("uniqueId")

            log.info(
                "TikTok user data | username=%s | id_present=%s | uniqueId=%s",
                username,
                bool(user_id),
                unique_id
            )

            if unique_id:

                returned_username = str(
                    unique_id
                ).strip().lower()

                requested_username = username.strip().lower()

                if returned_username == requested_username:
                    return "taken"

                log.warning(
                    "TikTok username mismatch | requested=%s | returned=%s",
                    username,
                    unique_id
                )

                return "unknown"

            if user_id:
                return "unknown"

    status_code = detail.get("statusCode")

    try:
        status_code = int(status_code)

    except (TypeError, ValueError):

        log.warning(
            "TikTok status code missing or invalid | username=%s | value=%s",
            username,
            status_code
        )

        return "unknown"

    log.info(
        "TikTok profile status | username=%s | statusCode=%s",
        username,
        status_code
    )

    if status_code in (10202, 10221):
        return "candidate"

    return "unknown"


# ================= KEYBOARDS =================

def main_keyboard():

    kb = InlineKeyboardMarkup(row_width=2)

    kb.add(
        InlineKeyboardButton(
            "🔹 يوزرات ثلاثية",
            callback_data="length:3"
        ),
        InlineKeyboardButton(
            "🔸 يوزرات رباعية",
            callback_data="length:4"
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


def category_keyboard(length):

    kb = InlineKeyboardMarkup(row_width=2)

    kb.add(
        InlineKeyboardButton(
            "🔤 حروف فقط",
            callback_data=f"gen:{length}:letters"
        ),
        InlineKeyboardButton(
            "🔢 أرقام فقط",
            callback_data=f"gen:{length}:digits"
        )
    )

    kb.add(
        InlineKeyboardButton(
            "🔠 حروف وأرقام",
            callback_data=f"gen:{length}:mixed"
        ),
        InlineKeyboardButton(
            "✳️ مع نقطة أو _",
            callback_data=f"gen:{length}:symbols"
        )
    )

    kb.add(
        InlineKeyboardButton(
            "🔙 رجوع",
            callback_data="back:main"
        )
    )

    return kb


def candidate_keyboard(candidate_id, username):

    kb = InlineKeyboardMarkup(row_width=2)

    url = "https://www.tiktok.com/@" + quote(
        username,
        safe=""
    )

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


# ================= BOT HANDLERS =================

@bot.message_handler(commands=["start", "help"])
def start(message):

    log.info(
        "START command received | user_id=%s | chat_id=%s",
        message.from_user.id,
        message.chat.id
    )

    text = (
        "👋 أهلاً بك في TikTok Username Hunter\n\n"
        "🎯 بوت البحث عن اليوزرات الثلاثية والرباعية.\n\n"
        "المميزات:\n"
        "• البحث عن يوزرات من 3 خانات.\n"
        "• البحث عن يوزرات من 4 خانات.\n"
        "• حروف وأرقام وخليط ورموز.\n"
        "• فحص مبدئي لحالة الاسم.\n"
        "• حفظ النتائج التي تؤكدها بنفسك.\n"
        "• إحصائيات خاصة بك.\n\n"
        "⚠️ الفحص الخارجي لا يضمن توفر الاسم.\n"
        "التأكيد النهائي يكون من داخل تطبيق TikTok.\n\n"
        "اختر طول اليوزر:"
    )

    send_message_with_retry(
        message.chat.id,
        text,
        reply_markup=main_keyboard()
    )


@bot.callback_query_handler(
    func=lambda call: call.data.startswith("length:")
)
def length_callback(call):

    try:
        length = int(call.data.split(":")[1])

    except (IndexError, ValueError):

        bot.answer_callback_query(
            call.id,
            "اختيار غير صحيح"
        )

        return

    if length not in (3, 4):

        bot.answer_callback_query(
            call.id,
            "اختيار غير صحيح"
        )

        return

    bot.answer_callback_query(call.id)

    send_message_with_retry(
        call.message.chat.id,
        f"اختر نوع اليوزرات ذات {length} خانات:",
        reply_markup=category_keyboard(length)
    )


@bot.callback_query_handler(
    func=lambda call: call.data == "back:main"
)
def back_main_callback(call):

    bot.answer_callback_query(call.id)

    send_message_with_retry(
        call.message.chat.id,
        "اختر طول اليوزر:",
        reply_markup=main_keyboard()
    )


# ================= GENERATION AND CHECKING =================

def update_candidate_status(candidate_id, status):

    with connect_db() as conn:

        conn.execute(
            """
            UPDATE candidates
            SET status = %s, checked_at = %s
            WHERE id = %s
            """,
            (
                status,
                datetime.now(timezone.utc).isoformat(),
                candidate_id
            )
        )


def send_batch(chat_id, user_id, category, length, job_id):

    log.info(
        "Generation started | job_id=%s | user_id=%s | category=%s | length=%s",
        job_id,
        user_id,
        category,
        length
    )

    ensure_user(user_id)

    job = get_job(job_id)

    if not job:
        raise RuntimeError(
            f"Generation job {job_id} was not found"
        )

    found = [
        (row["id"], row["username"])
        for row in get_job_candidates(job_id)
    ]

    checked = int(job["checked"])
    taken = int(job["taken"])
    unknown = int(job["unknown"])
    attempts = int(job["attempts"])

    update_job_progress(
        job_id,
        status="running"
    )

    while len(found) < BATCH_SIZE and attempts < MAX_ATTEMPTS:

        attempts += 1

        username = generate_username(
            category,
            length
        )

        candidate_id = reserve_candidate(
            user_id,
            category,
            username,
            job_id
        )

        if candidate_id is None:

            update_job_progress(
                job_id,
                attempts=attempts
            )

            log.info(
                "Duplicate username skipped | username=%s",
                username
            )

            continue

        update_job_progress(
            job_id,
            attempts=attempts,
            status="running"
        )

        log.info(
            "Checking username | job_id=%s | username=%s | attempt=%s",
            job_id,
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

                conn.execute(
                    """
                    UPDATE stats
                    SET taken = taken + 1
                    WHERE user_id = %s
                    """,
                    (user_id,)
                )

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

        update_job_progress(
            job_id,
            attempts=attempts,
            checked=checked,
            taken=taken,
            unknown=unknown,
            found=len(found),
            status="running"
        )

        if len(found) < BATCH_SIZE and attempts < MAX_ATTEMPTS:
            time.sleep(CHECK_DELAY)

    log.info(
        "Generation checks finished | job_id=%s | checked=%s | candidates=%s | taken=%s | unknown=%s | attempts=%s",
        job_id,
        checked,
        len(found),
        taken,
        unknown,
        attempts
    )

    if not found:

        send_message_with_retry(
            chat_id,
            "لم أعثر على أسماء مرشحة في هذه الدفعة.\n\n"
            f"📏 طول اليوزر: {length}\n"
            f"🔍 تمت محاولة: {attempts}\n"
            f"❌ حسابات ظهرت في الفحص: {taken}\n"
            f"⚠️ تعذر التحقق منها: {unknown}\n\n"
            "قد تكون الأسماء مستخدمة أو تعذر على TikTok إكمال الفحص.\n"
            "هذه النتيجة لا تثبت أن جميع الأسماء محجوزة.",
            reply_markup=main_keyboard()
        )

        update_job_progress(
            job_id,
            status="completed",
            attempts=attempts,
            checked=checked,
            taken=taken,
            unknown=unknown,
            found=len(found)
        )

        return

    send_message_with_retry(
        chat_id,
        f"🔎 نتائج الفحص:\n\n"
        f"📏 طول اليوزر: {length}\n"
        f"🔍 تم فحص: {checked}\n"
        f"❌ حسابات تم استبعادها: {taken}\n"
        f"⚠️ تعذر فحصها: {unknown}\n"
        f"✅ أسماء مرشحة: {len(found)}\n\n"
        "هذه الأسماء لم يظهر لها حساب في الفحص المبدئي.\n"
        "تأكد من إمكانية حجزها داخل TikTok:"
    )

    for candidate_id, username in found:

        send_message_with_retry(
            chat_id,
            f"@{username}\n\n"
            "الحالة: مرشح للفحص النهائي.\n"
            "⚠️ لا يعني ذلك ضمان توفره.",
            reply_markup=candidate_keyboard(
                candidate_id,
                username
            )
        )

    send_message_with_retry(
        chat_id,
        "يمكنك بدء دفعة جديدة من القائمة:",
        reply_markup=main_keyboard()
    )

    update_job_progress(
        job_id,
        status="completed",
        attempts=attempts,
        checked=checked,
        taken=taken,
        unknown=unknown,
        found=len(found)
    )


def generation_worker(chat_id, user_id, category, length, job_id):

    log.info(
        "Generation worker started | job_id=%s | user_id=%s",
        job_id,
        user_id
    )

    try:

        send_batch(
            chat_id,
            user_id,
            category,
            length,
            job_id
        )

    except Exception:

        log.exception(
            "Generation worker failed | job_id=%s | user_id=%s",
            job_id,
            user_id
        )

        try:

            update_job_progress(
                job_id,
                status="queued"
            )

        except Exception:

            log.exception(
                "Could not preserve queued job state | job_id=%s",
                job_id
            )

        try:

            send_message_with_retry(
                chat_id,
                "تعذر إكمال عملية الفحص حالياً. "
                "تم الاحتفاظ بتقدمها لمحاولة استئنافها لاحقاً."
            )

        except Exception:

            log.exception(
                "Could not send generation error message"
            )

    finally:

        with ACTIVE_GENERATIONS_LOCK:
            ACTIVE_GENERATIONS.discard(user_id)

        log.info(
            "Generation worker finished | job_id=%s",
            job_id
        )


@bot.callback_query_handler(
    func=lambda call: call.data.startswith("gen:")
)
def generate_callback(call):

    parts = call.data.split(":")

    if len(parts) != 3:

        bot.answer_callback_query(
            call.id,
            "اختيار غير صحيح"
        )

        return

    try:

        length = int(parts[1])
        category = parts[2]

    except (ValueError, IndexError):

        bot.answer_callback_query(
            call.id,
            "اختيار غير صحيح"
        )

        return

    if length not in (3, 4) or category not in CATEGORIES:

        bot.answer_callback_query(
            call.id,
            "اختيار غير صحيح"
        )

        return

    user_id = call.from_user.id
    chat_id = call.message.chat.id

    log.info(
        "Generation button pressed | user_id=%s | category=%s | length=%s",
        user_id,
        category,
        length
    )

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

        send_message_with_retry(
            chat_id,
            "⏳ بدأت عملية البحث والفحص في الخلفية.\n"
            "سيصلك الرد عند اكتمال النتائج."
        )

        job_id = create_generation_job(
            chat_id,
            user_id,
            category,
            length
        )

        worker = threading.Thread(
            target=generation_worker,
            args=(
                chat_id,
                user_id,
                category,
                length,
                job_id
            ),
            daemon=True,
            name=f"generation-{user_id}"
        )

        worker.start()

        log.info(
            "Generation thread launched | user_id=%s | category=%s | length=%s",
            user_id,
            category,
            length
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

        row = conn.execute(
            """
            SELECT *
            FROM candidates
            WHERE id = %s AND user_id = %s
            """,
            (
                candidate_id,
                user_id
            )
        ).fetchone()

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

        conn.execute(
            """
            UPDATE candidates
            SET status = %s, checked_at = %s
            WHERE id = %s
            """,
            (
                status,
                datetime.now(timezone.utc).isoformat(),
                candidate_id
            )
        )

        column = (
            "available"
            if status == "available"
            else "taken"
        )

        conn.execute(
            f"""
            UPDATE stats
            SET {column} = {column} + 1
            WHERE user_id = %s
            """,
            (user_id,)
        )

    bot.answer_callback_query(
        call.id,
        "تم حفظ تأكيدك"
    )

    if status == "available":

        send_message_with_retry(
            call.message.chat.id,
            f"🎉 تم حفظ @{row['username']} ضمن الأسماء التي أكدت قبولها داخل TikTok."
        )

    else:

        send_message_with_retry(
            call.message.chat.id,
            f"تم حفظ @{row['username']} على أنه غير متاح."
        )


@bot.callback_query_handler(
    func=lambda call: call.data.startswith("available:")
)
def available_callback(call):

    save_result(
        call,
        "available"
    )


@bot.callback_query_handler(
    func=lambda call: call.data.startswith("taken:")
)
def taken_callback(call):

    save_result(
        call,
        "taken"
    )


# ================= STATISTICS =================

def show_stats(chat_id, user_id):

    ensure_user(user_id)

    with connect_db() as conn:

        row = conn.execute(
            """
            SELECT *
            FROM stats
            WHERE user_id = %s
            """,
            (user_id,)
        ).fetchone()

    text = (
        "📊 إحصائياتك\n\n"
        f"🎲 إجمالي الأسماء المفحوصة: {row['generated']}\n"
        f"✅ أكد TikTok قبولها: {row['available']}\n"
        f"❌ أسماء ظهرت كمستخدمة: {row['taken']}"
    )

    send_message_with_retry(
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

        rows = conn.execute(
            """
            SELECT username, status
            FROM candidates
            WHERE user_id = %s
            AND status IN ('available', 'taken')
            ORDER BY checked_at DESC
            LIMIT 20
            """,
            (call.from_user.id,)
        ).fetchall()

    if not rows:

        bot.answer_callback_query(call.id)

        send_message_with_retry(
            call.message.chat.id,
            "لا توجد نتائج مؤكدة محفوظة حتى الآن.",
            reply_markup=main_keyboard()
        )

        return

    lines = [
        "📁 آخر نتائجك المؤكدة:"
    ]

    for row in rows:

        label = (
            "أكد TikTok قبولها"
            if row["status"] == "available"
            else "غير متاح"
        )

        lines.append(
            f"@{row['username']} — {label}"
        )

    bot.answer_callback_query(call.id)

    send_message_with_retry(
        call.message.chat.id,
        "\n".join(lines),
        reply_markup=main_keyboard()
    )


# ================= FLASK WEBHOOK =================

@app.route("/", methods=["GET"])
def home():

    return jsonify({
        "status": "online",
        "service": "TikTok Username Hunter",
        "telegram": "webhook"
    })


@app.route("/health", methods=["GET"])
def health():

    return jsonify({
        "status": "healthy",
        "webhook_configured": WEBHOOK_CONFIGURED
    })


@app.route(WEBHOOK_PATH, methods=["POST"])
def telegram_webhook():

    supplied_secret = request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token",
        ""
    )

    if not supplied_secret or not hmac.compare_digest(
        supplied_secret,
        WEBHOOK_SECRET
    ):

        log.warning(
            "Telegram webhook rejected | invalid secret"
        )

        abort(403)

    if not request.is_json:

        log.warning(
            "Telegram webhook rejected | request is not JSON"
        )

        abort(400)

    try:

        data = request.get_json()

        # Diagnostic log: confirms Telegram update reached Flask.
        log.info(
            "Telegram update received | update_id=%s | message=%s | callback=%s",
            data.get("update_id"),
            bool(data.get("message")),
            bool(data.get("callback_query"))
        )

        update = telebot.types.Update.de_json(data)

        bot.process_new_updates([update])

        log.info(
            "Telegram update processed | update_id=%s",
            data.get("update_id")
        )

    except Exception:

        log.exception(
            "Failed to process incoming Telegram webhook update"
        )

        return jsonify({
            "ok": True
        }), 200

    return jsonify({
        "ok": True
    }), 200


# ================= JOB RECOVERY =================

def resume_pending_jobs():

    # Interrupted checks are marked unknown, not available.
    with connect_db() as conn:

        conn.execute(
            """
            UPDATE candidates
            SET status = 'unknown', checked_at = %s
            WHERE status = 'checking'
            """,
            (
                datetime.now(timezone.utc).isoformat(),
            )
        )

        conn.execute(
            """
            UPDATE generation_jobs
            SET status = 'queued', updated_at = NOW()
            WHERE status IN ('running', 'queued')
            """
        )

        jobs = conn.execute(
            """
            SELECT *
            FROM generation_jobs
            WHERE status = 'queued'
            ORDER BY id
            """
        ).fetchall()

    for job in jobs:

        user_id = int(job["user_id"])

        with ACTIVE_GENERATIONS_LOCK:

            if user_id in ACTIVE_GENERATIONS:
                continue

            ACTIVE_GENERATIONS.add(user_id)

        try:

            send_message_with_retry(
                int(job["chat_id"]),
                "♻️ تمت استعادة عملية الفحص السابقة بعد إعادة تشغيل الخدمة، "
                "وسيتم إكمالها من آخر تقدم محفوظ."
            )

        except Exception:

            log.exception(
                "Could not send resume notice | job_id=%s",
                job["id"]
            )

        worker = threading.Thread(
            target=generation_worker,
            args=(
                int(job["chat_id"]),
                user_id,
                job["category"],
                int(job["length"]),
                int(job["id"])
            ),
            daemon=True,
            name=f"resume-generation-{job['id']}"
        )

        worker.start()

        log.info(
            "Queued generation job resumed | job_id=%s | user_id=%s",
            job["id"],
            user_id
        )


# ================= STARTUP =================

init_db()

configure_webhook()

resume_pending_jobs()

log.info(
    "TikTok Username Hunter application initialized with Supabase PostgreSQL"
)
