import asyncio
import logging
import os
import html
import json
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
import uuid
import secrets
import re
import aiohttp
import sqlite3
import tempfile
from datetime import datetime, timezone

import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message, CallbackQuery, PreCheckoutQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton, LabeledPrice, WebAppInfo, FSInputFile
)
from aiogram.utils.deep_linking import create_start_link
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()
DB_PATH = Path(os.getenv("DB_PATH", "jakoni.sqlite3")).expanduser()
DEPOSIT_MIN_STARS = 10
DEPOSIT_MAX_STARS = 5000
WAITING_DEPOSIT_AMOUNT = set()
WAITING_PROMO_CODE = set()
WAITING_DATABASE_RESTORE = set()
WAITING_BROADCAST_CONTENT = {}
WAITING_BROADCAST_BUTTON = {}
WAITING_STICKER_ID = set()
BOT_BROADCAST_JOBS = {}

# ID владельца добавлен напрямую и также может быть указан в Railway Variables.
ADMIN_IDS = {1001346082}
ADMIN_IDS.update(
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
)

CHANNELS = []
for i in range(1, 4):
    channel = os.getenv(f"CHANNEL_{i}", "").strip()
    url = os.getenv(f"CHANNEL_{i}_URL", "").strip()
    if channel and url:
        CHANNELS.append((channel, url))

# Фиксированная награда в 🌑 за активацию реферала по каждому уровню.
REWARD = {
    1: Decimal("7.00"),
    2: Decimal("4.00"),
    3: Decimal("2.00")
}
TASKS = [
    (5, Decimal("40.00")),
    (10, Decimal("100.00")),
    (50, Decimal("700.00"))
]
MIN_ORDER_CENTS = 40000  # 400 JAKONI Stars = 400 RUB при курсе 1 Star = 1 RUB

logging.basicConfig(level=logging.INFO)
# Aiogram emits one INFO record for every handled Telegram update. At high
# traffic this can exceed Railway's log ingestion limit without adding value.
logging.getLogger("aiogram.event").setLevel(logging.WARNING)
dp = Dispatcher()

# Состояние ожидания фото товара для команды /setphoto ID.
WAITING_PRODUCT_PHOTO = set()


def db():
    # Give concurrent Mini App / bot transactions time to pass SQLite write locks.
    return aiosqlite.connect(DB_PATH, timeout=30)


def money(cents):
    cents = int(cents or 0)
    return f"{cents // 100}.{cents % 100:02d} 🌑"


def is_admin(user_id):
    return user_id in ADMIN_IDS


def main_keyboard():
    rows = []
    if WEBAPP_URL:
        rows.append([KeyboardButton(text="🚀 Открыть JAKONI UP", web_app=WebAppInfo(url=WEBAPP_URL))])
    rows.extend([
        [KeyboardButton(text="⭐ Мой баланс"), KeyboardButton(text="🎟 Промокод / чек")],
        [KeyboardButton(text="👤 Мой профиль")],
        [KeyboardButton(text="📱 Подтвердить номер", request_contact=True)]
    ])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)


def admin_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📦 Заказы", callback_data="adm:orders")],
        [InlineKeyboardButton(text="🛍 Товары", callback_data="adm:products")],
        [InlineKeyboardButton(text="📊 Статистика", callback_data="adm:stats")],
        [InlineKeyboardButton(text="📣 Рассылка", callback_data="adm:broadcast")],
        [InlineKeyboardButton(text="❌ Закрыть", callback_data="adm:close")]
    ])


async def init_db():
    async with db() as con:
        # WAL allows bot polling and Mini App requests to read while writes occur.
        await con.execute("PRAGMA journal_mode=WAL")
        await con.execute("PRAGMA synchronous=NORMAL")
        await con.execute("PRAGMA busy_timeout=30000")
        await con.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            referrer_id INTEGER,
            is_active INTEGER NOT NULL DEFAULT 0,
            balance_cents INTEGER NOT NULL DEFAULT 0,
            total_earned_cents INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        await con.execute("""
        CREATE TABLE IF NOT EXISTS ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            amount_cents INTEGER NOT NULL,
            reason TEXT NOT NULL,
            unique_key TEXT UNIQUE,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        await con.execute("""
        CREATE TABLE IF NOT EXISTS task_claims (
            user_id INTEGER NOT NULL,
            threshold INTEGER NOT NULL,
            claimed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(user_id, threshold)
        )""")
        await con.execute("""
        CREATE TABLE IF NOT EXISTS screen_state (
            user_id INTEGER PRIMARY KEY,
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            banner_message_id INTEGER
        )""")
        await con.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL,
            name TEXT NOT NULL,
            price_cents INTEGER NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            photo_file_id TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        await con.execute("""
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            product_id INTEGER,
            product_name TEXT NOT NULL,
            price_cents INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        await con.execute("""
        CREATE TABLE IF NOT EXISTS user_blocks (
            user_id INTEGER PRIMARY KEY,
            reason TEXT NOT NULL DEFAULT '',
            blocked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        await con.execute("CREATE TABLE IF NOT EXISTS app_security_flags (id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,device_hash TEXT NOT NULL,matched_accounts_json TEXT NOT NULL DEFAULT '[]',status TEXT NOT NULL DEFAULT 'review',created_at REAL NOT NULL,updated_at REAL NOT NULL,UNIQUE(user_id,device_hash))")
        await con.execute("CREATE TABLE IF NOT EXISTS app_account_security (user_id INTEGER PRIMARY KEY,status TEXT NOT NULL DEFAULT 'review',reason TEXT NOT NULL DEFAULT '',updated_at REAL NOT NULL,updated_by INTEGER NOT NULL DEFAULT 0)")
        await con.execute("CREATE TABLE IF NOT EXISTS app_broadcasts (id INTEGER PRIMARY KEY AUTOINCREMENT,title TEXT NOT NULL,message_text TEXT NOT NULL,target TEXT NOT NULL DEFAULT 'all',media_type TEXT NOT NULL DEFAULT '',media_path TEXT NOT NULL DEFAULT '',media_name TEXT NOT NULL DEFAULT '',buttons_json TEXT NOT NULL DEFAULT '[]',status TEXT NOT NULL DEFAULT 'draft',total INTEGER NOT NULL DEFAULT 0,sent INTEGER NOT NULL DEFAULT 0,failed INTEGER NOT NULL DEFAULT 0,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,started_at TEXT,finished_at TEXT,source_chat_id INTEGER,source_message_id INTEGER)")
        await con.execute("CREATE TABLE IF NOT EXISTS app_broadcast_recipients (id INTEGER PRIMARY KEY AUTOINCREMENT,broadcast_id INTEGER NOT NULL,user_id INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'pending',error TEXT NOT NULL DEFAULT '',sent_at TEXT,UNIQUE(broadcast_id,user_id))")
        cur = await con.execute('PRAGMA table_info(app_broadcasts)')
        broadcast_cols = {row[1] for row in await cur.fetchall()}
        if 'source_chat_id' not in broadcast_cols: await con.execute('ALTER TABLE app_broadcasts ADD COLUMN source_chat_id INTEGER')
        if 'source_message_id' not in broadcast_cols: await con.execute('ALTER TABLE app_broadcasts ADD COLUMN source_message_id INTEGER')
        await con.execute("""
        CREATE TABLE IF NOT EXISTS section_banners (
            section_key TEXT PRIMARY KEY,
            photo_file_id TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        await con.execute("""
        CREATE TABLE IF NOT EXISTS deposits (
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            provider TEXT NOT NULL,
            provider_invoice_id TEXT NOT NULL UNIQUE,
            amount_cents INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            pay_url TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            paid_at TEXT
        )""")
        await con.execute("""
        CREATE TABLE IF NOT EXISTS stars_payments (
            payload TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            stars INTEGER NOT NULL,
            rub_cents INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            telegram_charge_id TEXT UNIQUE,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            paid_at TEXT
        )""")
        await con.execute("""CREATE TABLE IF NOT EXISTS star_payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL UNIQUE, user_id INTEGER NOT NULL,
            stars INTEGER NOT NULL, credit_cents INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            telegram_charge_id TEXT NOT NULL DEFAULT '', provider_charge_id TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL, paid_at REAL NOT NULL DEFAULT 0, refunded_at REAL NOT NULL DEFAULT 0
        )""")
        await con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_star_payments_charge ON star_payments(telegram_charge_id) WHERE telegram_charge_id<>''")
        cur = await con.execute('PRAGMA table_info(star_payments)')
        payment_columns = {row[1] for row in await cur.fetchall()}
        for col, definition in (
            ('base_credit_cents', 'INTEGER NOT NULL DEFAULT 0'),
            ('promo_id', 'INTEGER NOT NULL DEFAULT 0'),
            ('promo_code', "TEXT NOT NULL DEFAULT ''"),
            ('promo_bonus_cents', 'INTEGER NOT NULL DEFAULT 0'),
        ):
            if col not in payment_columns:
                await con.execute(f'ALTER TABLE star_payments ADD COLUMN {col} {definition}')
        await con.execute('''CREATE TABLE IF NOT EXISTS app_topup_promos (
            id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL UNIQUE,
            percent INTEGER NOT NULL, max_uses INTEGER NOT NULL,
            uses INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')
        await con.execute('''CREATE TABLE IF NOT EXISTS app_topup_promo_redemptions (
            promo_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            payment_payload TEXT NOT NULL UNIQUE, bonus_cents INTEGER NOT NULL DEFAULT 0,
            redeemed_at REAL NOT NULL, PRIMARY KEY(promo_id,user_id))''')
        await con.execute("""CREATE TABLE IF NOT EXISTS star_payment_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, event_type TEXT NOT NULL,
            stars INTEGER NOT NULL DEFAULT 0, amount_cents INTEGER NOT NULL DEFAULT 0,
            telegram_charge_id TEXT NOT NULL DEFAULT '', details_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL
        )""")
        await con.execute("""
        CREATE TABLE IF NOT EXISTS promo_codes (
            code TEXT PRIMARY KEY,
            kind TEXT NOT NULL CHECK(kind IN ('promo','check')),
            total_cents INTEGER NOT NULL,
            reward_cents INTEGER NOT NULL,
            remainder_cents INTEGER NOT NULL DEFAULT 0,
            max_uses INTEGER NOT NULL,
            used_count INTEGER NOT NULL DEFAULT 0,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_by INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        await con.execute("""
        CREATE TABLE IF NOT EXISTS promo_activations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            amount_cents INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(code, user_id)
        )""")
        cur = await con.execute("PRAGMA table_info(screen_state)")
        columns = {row[1] for row in await cur.fetchall()}
        if "banner_message_id" not in columns:
            await con.execute("ALTER TABLE screen_state ADD COLUMN banner_message_id INTEGER")

        # Дополнительные таблицы Mini App: онлайн, лента дропа, инвентарь и Steam Trade URL.
        await con.execute("""CREATE TABLE IF NOT EXISTS app_presence (
            user_id INTEGER PRIMARY KEY, last_seen REAL NOT NULL
        )""")
        await con.execute("""CREATE TABLE IF NOT EXISTS drop_feed (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            display_name TEXT NOT NULL, item_name TEXT NOT NULL,
            item_value INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        await con.execute("""CREATE TABLE IF NOT EXISTS user_inventory (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            item_name TEXT NOT NULL, item_image TEXT NOT NULL DEFAULT '',
            value_cents INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'available',
            source TEXT NOT NULL DEFAULT 'case', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        await con.execute("""CREATE TABLE IF NOT EXISTS user_settings (
            user_id INTEGER PRIMARY KEY, steam_trade_url TEXT NOT NULL DEFAULT ''
        )""")
        await con.execute("""CREATE TABLE IF NOT EXISTS payout_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            amount_cents INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            processed_at TEXT
        )""")
        await con.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
            version TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")

        # Однократный перевод старых RUB-копеек в сотые доли JAKONI STARS.
        # Курс: 1 Telegram Star = 0,90 RUB, поэтому RUB / 0,90 = JAKONI STARS.
        cur = await con.execute("SELECT 1 FROM schema_migrations WHERE version='currency_jakoni_stars_v1'")
        if not await cur.fetchone():
            conversions = [
                ("users", "balance_cents"), ("users", "total_earned_cents"),
                ("ledger", "amount_cents"), ("products", "price_cents"),
                ("orders", "price_cents"), ("deposits", "amount_cents"),
                ("stars_payments", "rub_cents"), ("promo_codes", "total_cents"),
                ("promo_codes", "reward_cents"), ("promo_codes", "remainder_cents"),
                ("promo_activations", "amount_cents")
            ]
            for table, column in conversions:
                await con.execute(f"UPDATE {table} SET {column}=CAST(ROUND({column} * 10.0 / 9.0) AS INTEGER)")
            await con.execute("INSERT INTO schema_migrations(version) VALUES('currency_jakoni_stars_v1')")
        await con.commit()


# -------------------------
# Экраны
# -------------------------

async def delete_previous_screen(bot, user_id):
    async with db() as con:
        cur = await con.execute(
            "SELECT chat_id, message_id, banner_message_id FROM screen_state WHERE user_id=?", (user_id,)
        )
        row = await cur.fetchone()
        if row:
            for message_id in (row[1], row[2]):
                if message_id:
                    try:
                        await bot.delete_message(row[0], message_id)
                    except Exception:
                        logging.info("Previous screen message could not be deleted")
            await con.execute("DELETE FROM screen_state WHERE user_id=?", (user_id,))
            await con.commit()


async def save_screen(user_id, chat_id, message_id, banner_message_id=None):
    async with db() as con:
        await con.execute("""
        INSERT OR REPLACE INTO screen_state(user_id, chat_id, message_id, banner_message_id)
        VALUES (?, ?, ?, ?)
        """, (user_id, chat_id, message_id, banner_message_id))
        await con.commit()


async def get_banner(section_key):
    async with db() as con:
        cur = await con.execute(
            "SELECT photo_file_id FROM section_banners WHERE section_key=?", (section_key,)
        )
        row = await cur.fetchone()
        return row[0] if row else None


async def show_screen(message, user_id, text, reply_markup=None, banner_key=None):
    await delete_previous_screen(message.bot, user_id)
    markup = reply_markup or main_keyboard()
    banner_id = await get_banner(banner_key) if banner_key else None
    banner_message_id = None
    if banner_id and len(text) <= 1024:
        sent = await message.answer_photo(
            banner_id, caption=text, reply_markup=markup, parse_mode="HTML"
        )
    elif banner_id:
        photo = await message.answer_photo(banner_id)
        sent = await message.answer(text, reply_markup=markup, parse_mode="HTML")
        banner_message_id = photo.message_id
    else:
        sent = await message.answer(text, reply_markup=markup, parse_mode="HTML")
    await save_screen(user_id, sent.chat.id, sent.message_id, banner_message_id)


async def show_gate(message):
    await delete_previous_screen(message.bot, message.from_user.id)
    rows = [[InlineKeyboardButton(text=f"📢 Канал {i}", url=url)]
            for i, (_, url) in enumerate(CHANNELS, 1)]
    rows.append([InlineKeyboardButton(text="✅ Проверить подписку", callback_data="check_sub")])
    await message.answer(
        "💜 <b>JAKONI</b>\n<i>ПОДАРКИ И СКИНЫ ЗА КЛИК</i>\n"
        "━━━━━━━━━━━━━━━━━━\n\n🔐 <b>ДОСТУП К БОТУ</b>\n\n"
        "1️⃣ Подпишитесь на три канала.\n"
        "2️⃣ Нажмите кнопку проверки.\n\n🎁 После проверки вас ждут подарки и награды!",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML"
    )


async def is_blocked(user_id):
    async with db() as con:
        cur = await con.execute("SELECT 1 FROM user_blocks WHERE user_id=?", (user_id,))
        if await cur.fetchone() is not None:
            return True
        try:
            cur = await con.execute("SELECT 1 FROM app_account_security WHERE user_id=? AND status='blocked'", (user_id,))
            return await cur.fetchone() is not None
        except Exception:
            return False


async def flag_account_for_review(user_id, reason, signal_key):
    # Queue a non-blocking review. The phone number itself is never persisted.
    import time as _time
    now = _time.time()
    signal_hash = 'telegram_profile_signal:' + str(signal_key)
    async with db() as con:
        await con.execute("INSERT INTO app_security_flags(user_id,device_hash,matched_accounts_json,status,created_at,updated_at) VALUES(?,?,'[]','review',?,?) ON CONFLICT(user_id,device_hash) DO UPDATE SET status='review',updated_at=excluded.updated_at", (int(user_id), signal_hash, now, now))
        await con.execute("INSERT INTO app_account_security(user_id,status,reason,updated_at,updated_by) VALUES(?,'review',?,?,0) ON CONFLICT(user_id) DO UPDATE SET status=CASE WHEN app_account_security.status='blocked' THEN 'blocked' ELSE 'review' END, reason=CASE WHEN app_account_security.status='blocked' THEN app_account_security.reason WHEN instr(app_account_security.reason,excluded.reason)>0 THEN app_account_security.reason WHEN app_account_security.reason='' THEN excluded.reason ELSE app_account_security.reason || '; ' || excluded.reason END, updated_at=excluded.updated_at", (int(user_id), str(reason)[:300], now))
        await con.commit()


def has_persian_or_arabic_script(value):
    # A script marker only: it is not proof of nationality or location.
    return bool(re.search(r'[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]', str(value or '')))


async def is_subscribed(bot, user_id):
    if len(CHANNELS) != 3:
        return False

    # The previous sequential loop waited for three Telegram API round trips.
    # Check all required channels concurrently to reduce the user's wait time.
    results = await asyncio.gather(
        *(bot.get_chat_member(channel, user_id) for channel, _ in CHANNELS),
        return_exceptions=True,
    )
    subscribed = True
    for (channel, _), result in zip(CHANNELS, results):
        if isinstance(result, Exception):
            logging.warning(
                "Subscription check failed for %s: %s",
                channel, type(result).__name__,
            )
            subscribed = False
        elif result.status in ("left", "kicked"):
            subscribed = False
    return subscribed


async def ensure_user(user, referrer_id=None):
    async with db() as con:
        cur = await con.execute("SELECT user_id FROM users WHERE user_id=?", (user.id,))
        exists = await cur.fetchone()
        if exists:
            await con.execute(
                "UPDATE users SET username=?, first_name=? WHERE user_id=?",
                (user.username, user.first_name, user.id)
            )
        else:
            if referrer_id == user.id:
                referrer_id = None
            if referrer_id:
                cur = await con.execute("SELECT user_id FROM users WHERE user_id=?", (referrer_id,))
                if not await cur.fetchone():
                    referrer_id = None
            await con.execute("""
            INSERT INTO users(user_id, username, first_name, referrer_id)
            VALUES (?, ?, ?, ?)
            """, (user.id, user.username, user.first_name, referrer_id))
        await con.commit()
    profile_text = ' '.join(str(getattr(user, field, '') or '') for field in ('first_name', 'last_name', 'username'))
    if has_persian_or_arabic_script(profile_text):
        await flag_account_for_review(user.id, 'В имени или username обнаружены символы арабско-персидского письма (ручная проверка)', 'script')


# -------------------------
# Начисления и рефералы
# -------------------------

async def credit(user_id, amount, reason, unique_key):
    cents = int(amount * 100)
    async with db() as con:
        try:
            await con.execute("""
            INSERT INTO ledger(user_id, amount_cents, reason, unique_key)
            VALUES (?, ?, ?, ?)
            """, (user_id, cents, reason, unique_key))
            await con.execute("""
            UPDATE users
            SET balance_cents=balance_cents+?,
                total_earned_cents=total_earned_cents+?
            WHERE user_id=?
            """, (cents, cents, user_id))
            await con.commit()
        except aiosqlite.IntegrityError:
            await con.rollback()


async def check_tasks(user_id):
    if not user_id:
        return
    async with db() as con:
        cur = await con.execute(
            "SELECT COUNT(*) FROM users WHERE referrer_id=? AND is_active=1", (user_id,)
        )
        count = (await cur.fetchone())[0]
        for threshold, reward in TASKS:
            if count >= threshold:
                cur = await con.execute(
                    "SELECT 1 FROM task_claims WHERE user_id=? AND threshold=?",
                    (user_id, threshold)
                )
                if not await cur.fetchone():
                    try:
                        await con.execute(
                            "INSERT INTO task_claims(user_id, threshold) VALUES (?, ?)",
                            (user_id, threshold)
                        )
                        await con.commit()
                    except aiosqlite.IntegrityError:
                        await con.rollback()
                        continue
                    await credit(
                        user_id, reward,
                        f"Задание: {threshold} активированных рефералов",
                        f"task:{user_id}:{threshold}"
                    )


async def activate_and_reward(user_id):
    async with db() as con:
        cur = await con.execute(
            "SELECT referrer_id, is_active FROM users WHERE user_id=?", (user_id,)
        )
        row = await cur.fetchone()
        if not row or row[1] == 1:
            return
        referrer = row[0]
        await con.execute("UPDATE users SET is_active=1 WHERE user_id=?", (user_id,))
        await con.commit()

    current = referrer
    for level in (1, 2, 3):
        if not current:
            break
        await credit(
            current, REWARD[level],
            f"Реферал: уровень {level}, пользователь {user_id}",
            f"ref:{user_id}:level:{level}"
        )
        async with db() as con:
            cur = await con.execute("SELECT referrer_id FROM users WHERE user_id=?", (current,))
            r = await cur.fetchone()
            current = r[0] if r else None
    await check_tasks(referrer)


async def check_access(message):
    uid = message.from_user.id
    if await is_blocked(uid):
        await message.answer("⛔ Ваш доступ к JAKONI ограничен. Обратитесь к администрации.")
        return False
    if not await is_subscribed(message.bot, uid):
        await show_gate(message)
        return False
    await activate_and_reward(uid)
    return True


async def main_menu(message):
    await show_screen(
        message, message.from_user.id,
        "💜 <b>JAKONI</b>\n<i>ПОДАРКИ И СКИНЫ ЗА КЛИК</i>\n"
        "━━━━━━━━━━━━━━━━━━\n\n✨ Добро пожаловать!\n\n"
        "Зарабатывай JAKONI STARS ⭐, приглашай друзей и открывай новые возможности в Mini App.\n\n🎁 Открой приложение кнопкой ниже 👇",
        banner_key="home"
    )


# -------------------------
# Клавиатуры магазина
# -------------------------

def product_kb(product_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛒 Купить", callback_data=f"buy:{product_id}")],
        [InlineKeyboardButton(text="⬅️ Назад в каталог", callback_data="shop:catalog")]
    ])


def shop_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎮 CS2-скины", callback_data="shop:cs2"),
         InlineKeyboardButton(text="🎁 Telegram-подарки", callback_data="shop:gifts")],
        [InlineKeyboardButton(text="📦 Мои заказы", callback_data="shop:history")]
    ])


async def send_catalog(target, category):
    category_value = "cs2" if category == "cs2" else "gifts"
    title = "🎮 <b>КАТАЛОГ CS2</b>" if category_value == "cs2" else "🎁 <b>TELEGRAM GIFTS</b>"
    async with db() as con:
        cur = await con.execute("""
        SELECT id, name, price_cents, description, photo_file_id
        FROM products WHERE category=? AND is_active=1 ORDER BY id DESC
        """, (category_value,))
        products = await cur.fetchall()

    if not products:
        await target.answer(
            f"{title}\n━━━━━━━━━━━━━━━━━━\n\n<i>Пока здесь нет товаров. Загляни позже!</i>",
            parse_mode="HTML", reply_markup=shop_kb()
        )
        return

    await target.answer(f"{title}\n━━━━━━━━━━━━━━━━━━\nВыбери товар 👇", parse_mode="HTML")
    for pid, name, price, description, photo_id in products:
        caption = (
            f"💎 <b>{html.escape(name)}</b>\n\n"
            f"{html.escape(description or 'Описание скоро появится.')}\n\n"
            f"💰 Цена: <b>{money(price)}</b>"
        )
        markup = product_kb(pid)
        if photo_id:
            await target.answer_photo(photo_id, caption=caption, parse_mode="HTML", reply_markup=markup)
        else:
            await target.answer(caption, parse_mode="HTML", reply_markup=markup)


# -------------------------
# Пополнение баланса через Telegram Stars
# Курс пополнения: 1 Telegram Star = 1.2 🌑
# -------------------------


def stars_deposit_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⭐ 100 Stars · 120 🌑", callback_data="stars:100"),
         InlineKeyboardButton(text="⭐ 300 Stars · 360 🌑", callback_data="stars:300")],
        [InlineKeyboardButton(text="⭐ 500 Stars · 600 🌑", callback_data="stars:500"),
         InlineKeyboardButton(text="⭐ 1 000 Stars · 1 200 🌑", callback_data="stars:1000")],
        [InlineKeyboardButton(text="⭐ 2 500 Stars · 3 000 🌑", callback_data="stars:2500"),
         InlineKeyboardButton(text="⭐ 5 000 Stars · 6 000 🌑", callback_data="stars:5000")],
        [InlineKeyboardButton(text="✍️ Своя сумма в Stars", callback_data="stars:custom")],
        [InlineKeyboardButton(text="🔙 Назад", callback_data="nav:home")]
    ])


async def deposit_section(message: Message):
    if not await check_access(message):
        return
    await show_screen(
        message, message.from_user.id,
        "⭐ <b>ПОПОЛНЕНИЕ JAKONI</b>\n━━━━━━━━━━━━━━━━━━\n\n"
        "Оплата проходит прямо внутри Telegram.\n\n"
        "💱 Курс пополнения: <b>1 Telegram Star = 1.2 🌑</b>\n"
        "Выбери пакет или укажи своё количество Stars.\n"
        f"Минимум: {DEPOSIT_MIN_STARS} ⭐ · максимум: {DEPOSIT_MAX_STARS} ⭐\n\n"
        "Баланс зачисляется только после подтверждённого платежа Telegram.",
        stars_deposit_keyboard(), banner_key="balance"
    )


@dp.message(F.text == "➕ Пополнить баланс")
async def deposit_section_handler(message: Message):
    await deposit_section(message)


@dp.callback_query(F.data.startswith("stars:"))
async def stars_choose(call: CallbackQuery):
    if await is_blocked(call.from_user.id) or not await is_subscribed(call.bot, call.from_user.id):
        await call.answer("Доступ закрыт. Проверь подписку.", show_alert=True)
        return
    value = call.data.split(":", 1)[1]
    if value == "custom":
        WAITING_DEPOSIT_AMOUNT.add(call.from_user.id)
        await call.message.answer(
            f"✍️ Отправь количество Stars целым числом ({DEPOSIT_MIN_STARS}–{DEPOSIT_MAX_STARS}).\n"
            "Например: <code>750</code>. Для отмены — /cancel.", parse_mode="HTML"
        )
        await call.answer()
        return
    await create_stars_invoice(call.bot, call.from_user.id, int(value), call.message.chat.id)
    await call.answer("Счёт создан")


async def create_stars_invoice(bot: Bot, user_id: int, stars: int, chat_id: int):
    if stars < DEPOSIT_MIN_STARS or stars > DEPOSIT_MAX_STARS:
        await bot.send_message(chat_id, f"Сумма должна быть от {DEPOSIT_MIN_STARS} до {DEPOSIT_MAX_STARS} ⭐.")
        return
    payload = uuid.uuid4().hex
    credit_cents = stars * 120  # 1 Telegram Star = 1.2 внутренней 🌑; баланс хранится в сотых долях.
    async with db() as con:
        await con.execute(
            "INSERT INTO star_payments(payload,user_id,stars,credit_cents,status,created_at) VALUES(?,?,?,?,'pending',strftime('%s','now'))",
            (payload, user_id, stars, credit_cents)
        )
        await con.commit()
    await bot.send_invoice(
        chat_id=chat_id,
        title="Пополнение баланса JAKONI",
        description=f"Зачисление {stars * 1.2:.0f} 🌑 на внутренний баланс JAKONI UP",
        payload=payload,
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=f"{stars} Telegram Stars", amount=stars)],
    )


@dp.message(lambda m: bool(m.from_user and m.from_user.id in WAITING_DEPOSIT_AMOUNT))
async def receive_stars_amount(message: Message):
    uid = message.from_user.id
    raw = (message.text or "").strip().replace(" ", "")
    if not raw.isdigit():
        await message.answer("Введи целое количество Stars, например 750, или /cancel.")
        return
    stars = int(raw)
    if not DEPOSIT_MIN_STARS <= stars <= DEPOSIT_MAX_STARS:
        await message.answer(f"Количество должно быть от {DEPOSIT_MIN_STARS} до {DEPOSIT_MAX_STARS} ⭐.")
        return
    WAITING_DEPOSIT_AMOUNT.discard(uid)
    await create_stars_invoice(message.bot, uid, stars, message.chat.id)


@dp.pre_checkout_query()
async def stars_pre_checkout(query):
    async with db() as con:
        cur = await con.execute(
            "SELECT user_id,stars,status FROM star_payments WHERE payload=?", (query.invoice_payload,)
        )
        row = await cur.fetchone()
    if (not row or row[0] != query.from_user.id or row[1] != query.total_amount
            or query.currency != "XTR" or row[2] != "pending"):
        await query.answer(ok=False, error_message="Счёт недействителен или уже обработан. Создай новый счёт.")
        return
    await query.answer(ok=True)


@dp.message(F.successful_payment)
async def stars_successful_payment(message: Message):
    payment = message.successful_payment
    payload = payment.invoice_payload
    charge_id = payment.telegram_payment_charge_id
    provider_id = payment.provider_payment_charge_id or ""
    if payment.currency != "XTR" or not charge_id:
        logging.warning("Rejected Stars payment with invalid currency/charge id")
        return
    async with db() as con:
        await con.execute("BEGIN IMMEDIATE")
        cur = await con.execute(
            "SELECT user_id,stars,credit_cents,status,promo_id,promo_code,promo_bonus_cents FROM star_payments WHERE payload=?", (payload,)
        )
        row = await cur.fetchone()
        if (not row or row[0] != message.from_user.id or row[1] != payment.total_amount
                or row[3] != "pending" or not DEPOSIT_MIN_STARS <= int(row[1]) <= DEPOSIT_MAX_STARS):
            await con.rollback()
            logging.warning("Ignored duplicate/invalid Stars payment payload=%s user=%s", payload, message.from_user.id)
            return
        cur = await con.execute("SELECT 1 FROM star_payments WHERE telegram_charge_id=?", (charge_id,))
        if await cur.fetchone():
            await con.rollback()
            return
        user_id, stars, credit_cents, _ = row[:4]
        await con.execute(
            "INSERT OR IGNORE INTO users(user_id,is_active,balance_cents,total_earned_cents) VALUES(?,1,0,0)",
            (user_id,)
        )
        await con.execute(
            "UPDATE users SET balance_cents=balance_cents+? WHERE user_id=?",
            (credit_cents, user_id)
        )
        ledger_cur = await con.execute(
            "INSERT OR IGNORE INTO ledger(user_id,amount_cents,reason,unique_key) VALUES(?,?,?,?)",
            (user_id, credit_cents, f"Пополнение Telegram Stars: {stars} ⭐", f"stars:{payload}")
        )
        if ledger_cur.rowcount != 1:
            await con.rollback()
            logging.warning("Duplicate ledger key for Stars payment payload=%s", payload)
            return
        promo_id = int(row[4] or 0)
        promo_code = str(row[5] or '')
        promo_bonus_cents = int(row[6] or 0)
        if promo_id and promo_code:
            cur = await con.execute(
                "UPDATE app_topup_promos SET uses=uses+1 WHERE id=? AND active=1 AND uses<max_uses",
                (promo_id,)
            )
            if cur.rowcount == 1:
                await con.execute(
                    "INSERT OR IGNORE INTO app_topup_promo_redemptions(promo_id,user_id,payment_payload,bonus_cents,redeemed_at) VALUES(?,?,?,?,strftime('%s','now'))",
                    (promo_id,user_id,payload,promo_bonus_cents)
                )
        await con.execute(
            "UPDATE star_payments SET status='paid',telegram_charge_id=?,provider_charge_id=?,paid_at=strftime('%s','now') WHERE payload=?",
            (charge_id, provider_id, payload)
        )
        await con.execute(
            "INSERT INTO star_payment_events(user_id,event_type,stars,amount_cents,telegram_charge_id,details_json,created_at) VALUES(?,?,?,?,?,?,strftime('%s','now'))",
            (user_id, "successful_payment", stars, credit_cents, charge_id,
             __import__('json').dumps({"payload": payload, "provider_charge_id": provider_id}, ensure_ascii=False))
        )
        await con.commit()
    await message.answer(
        "✅ <b>ПОПОЛНЕНИЕ УСПЕШНО</b>\n\n"
        f"⭐ Оплачено: <b>{stars} Stars</b>\n"
        f"💰 Зачислено: <b>{credit_cents / 100:.2f} 🌑</b>\n"
        + (f"🎟 Бонус промокода {promo_code}: <b>+{promo_bonus_cents / 100:.2f} 🌑</b>\n" if promo_bonus_cents else "")
        + "\nСпасибо, что выбираешь JAKONI! 💙", parse_mode="HTML", reply_markup=main_keyboard()
    )
    for admin_id in ADMIN_IDS:
        if admin_id != user_id:
            try:
                await message.bot.send_message(admin_id, f"⭐ Новое пополнение JAKONI\nПользователь: <code>{user_id}</code>\nСумма: {stars} ⭐ → {credit_cents / 100:.2f} 🌑", parse_mode="HTML")
            except Exception:
                pass


@dp.message(F.refunded_payment)
async def stars_refunded_payment(message: Message):
    refund = message.refunded_payment
    if not refund or refund.currency != "XTR":
        return
    charge_id = refund.telegram_payment_charge_id
    async with db() as con:
        await con.execute("BEGIN IMMEDIATE")
        cur = await con.execute(
            "SELECT user_id,stars,credit_cents,status FROM star_payments WHERE telegram_charge_id=?", (charge_id,)
        )
        row = await cur.fetchone()
        if not row or row[3] != "paid" or row[1] != refund.total_amount:
            await con.rollback()
            return
        uid, stars, credit_cents, _ = row
        await con.execute("UPDATE users SET balance_cents=balance_cents-? WHERE user_id=?", (credit_cents, uid))
        await con.execute(
            "UPDATE star_payments SET status='refunded',refunded_at=strftime('%s','now') WHERE telegram_charge_id=?", (charge_id,)
        )
        await con.execute(
            "INSERT OR IGNORE INTO ledger(user_id,amount_cents,reason,unique_key) VALUES(?,?,?,?)",
            (uid, -credit_cents, f"Возврат Telegram Stars: {stars} ⭐", f"stars-refund:{charge_id}")
        )
        await con.execute(
            "INSERT INTO star_payment_events(user_id,event_type,stars,amount_cents,telegram_charge_id,details_json,created_at) VALUES(?,?,?,?,?,?,strftime('%s','now'))",
            (uid, "refunded_payment", stars, -credit_cents, charge_id, "{}")
        )
        await con.commit()
    await message.answer("↩️ Telegram подтвердил возврат платежа. Сумма пополнения вычтена из баланса.")


@dp.message(Command("paysupport"))
async def payment_support(message: Message):
    await message.answer(
        "💬 <b>Поддержка платежей JAKONI</b>\n\n"
        "Если Stars списались, но баланс не пополнился, отправь администрации свой Telegram ID, сумму Stars и время платежа.\n"
        "Не отправляй никому коды входа или пароли.",
        parse_mode="HTML"
    )


@dp.message(Command("cancel"))
async def cancel_pending_action(message: Message):
    had_sticker_id = message.from_user.id in WAITING_STICKER_ID
    WAITING_STICKER_ID.discard(message.from_user.id)
    had_broadcast = WAITING_BROADCAST_CONTENT.pop(message.from_user.id, None) is not None
    had_broadcast_button = WAITING_BROADCAST_BUTTON.pop(message.from_user.id, None) is not None
    had_deposit = message.from_user.id in WAITING_DEPOSIT_AMOUNT
    WAITING_DEPOSIT_AMOUNT.discard(message.from_user.id)
    had_promo = message.from_user.id in WAITING_PROMO_CODE
    WAITING_PROMO_CODE.discard(message.from_user.id)
    if had_deposit or had_promo or had_broadcast or had_broadcast_button or had_sticker_id:
        await message.answer("❎ Действие отменено.", reply_markup=main_keyboard())
    else:
        await message.answer("Нет активного действия для отмены.")


@dp.message(Command("stickerid"))
async def request_sticker_file_id(message: Message):
    if not is_admin(message.from_user.id):
        return
    WAITING_BROADCAST_CONTENT.pop(message.from_user.id, None)
    WAITING_BROADCAST_BUTTON.pop(message.from_user.id, None)
    WAITING_STICKER_ID.add(message.from_user.id)
    await message.answer('Отправь один стикер (в том числе премиум). Я покажу его file_id для центра рассылок.')


@dp.message(lambda m: bool(m.from_user and m.sticker and m.from_user.id in WAITING_STICKER_ID))
async def show_sticker_file_id(message: Message):
    if not message.from_user or message.from_user.id not in WAITING_STICKER_ID or not is_admin(message.from_user.id):
        return
    WAITING_STICKER_ID.discard(message.from_user.id)
    await message.answer('📎 <b>Telegram file_id стикера:</b>\n<code>' + html.escape(message.sticker.file_id) + '</code>', parse_mode='HTML')


@dp.message(F.contact)
async def inspect_shared_contact(message: Message):
    contact = message.contact
    if not message.from_user or not contact or contact.user_id != message.from_user.id:
        await message.answer('Отправь только собственный номер через кнопку Telegram.')
        return
    phone = re.sub(r'[^0-9+]', '', str(contact.phone_number or ''))
    if phone.startswith('+98') or phone.startswith('0098') or (phone.startswith('98') and len(phone) >= 11):
        await flag_account_for_review(message.from_user.id, 'Пользователь добровольно поделился номером с кодом +98 (ручная проверка)', 'phone98')
        await message.answer('Номер принят. Аккаунт направлен на дополнительную проверку администрацией. Автоматической блокировки нет.', reply_markup=main_keyboard())
    else:
        await message.answer('Номер принят. Дополнительная проверка по коду +98 не требуется.', reply_markup=main_keyboard())


# -------------------------
# Старт и проверка подписки
# -------------------------

@dp.message(lambda m: bool(m.from_user and m.from_user.id in WAITING_BROADCAST_BUTTON))
async def broadcast_button_state_router(message: Message):
    await capture_broadcast_button_input(message)


@dp.message(lambda m: bool(m.from_user and m.from_user.id in WAITING_BROADCAST_CONTENT))
async def broadcast_state_router(message: Message):
    await capture_broadcast_message(message)


@dp.message(CommandStart())
async def start(message: Message, bot: Bot):
    args = message.text.split(maxsplit=1)
    ref_id = int(args[1]) if len(args) > 1 and args[1].isdigit() else None
    await ensure_user(message.from_user, ref_id)
    if await is_blocked(message.from_user.id):
        await message.answer("⛔ Ваш доступ к JAKONI ограничен. Обратитесь к администрации.")
        return
    if await is_subscribed(bot, message.from_user.id):
        await activate_and_reward(message.from_user.id)
        if len(args) > 1 and args[1].startswith("check_"):
            try:
                ok, result = await activate_reward_code(message.from_user.id, args[1][6:])
                await message.answer(result, parse_mode="HTML")
            except ValueError:
                await message.answer("⚠️ Ссылка на чек некорректна или устарела.")
            await main_menu(message)
            return
        if len(args) > 1:
            target = args[1].lower()
            if target == "deposit":
                await deposit_section(message); return
            if target == "shop":
                await shop_section(message); return
            if target == "referrals":
                await referrals_section(message); return
            if target == "games":
                await games_section(message); return
            if target == "checks":
                await promo_entry(message); return
        await main_menu(message)
    else:
        await show_gate(message)


@dp.callback_query(F.data == "check_sub")
async def check_sub(call: CallbackQuery, bot: Bot):
    if await is_blocked(call.from_user.id):
        await call.answer("Доступ ограничен.", show_alert=True)
        return
    if await is_subscribed(bot, call.from_user.id):
        await activate_and_reward(call.from_user.id)
        try:
            await call.message.delete()
        except Exception:
            pass
        await main_menu(call.message)
        await call.answer("💜 Доступ открыт!")
    else:
        await call.answer("Вы подписались не на все каналы.", show_alert=True)


# -------------------------
# Разделы пользователя
# -------------------------

@dp.message(F.text == "⭐ Мой баланс")
async def balance_section(message: Message):
    if not await check_access(message):
        return
    uid = message.from_user.id
    async with db() as con:
        cur = await con.execute(
            "SELECT balance_cents, total_earned_cents FROM users WHERE user_id=?", (uid,)
        )
        balance, earned = await cur.fetchone()
        cur = await con.execute("""
        SELECT amount_cents, reason, created_at FROM ledger
        WHERE user_id=? ORDER BY id DESC LIMIT 7
        """, (uid,))
        history = await cur.fetchall()
    history_text = "".join(
        f"\n▪️ {'+' if amount >= 0 else ''}{money(amount)} — {html.escape(reason)}\n"
        f"   <i>{date}</i>\n"
        for amount, reason, date in history
    ) or "\n<i>Операций пока нет.</i>"
    text = (
        "💰 <b>МОЙ БАЛАНС</b>\n━━━━━━━━━━━━━━━━━━\n\n"
        f"💎 Доступно: <b>{money(balance)}</b>\n"
        f"📈 Всего начислено: <b>{money(earned)}</b>\n\n"
        "📜 <b>ИСТОРИЯ ОПЕРАЦИЙ</b>\n━━━━━━━━━━━━━━━━━━"
        f"{history_text}\n━━━━━━━━━━━━━━━━━━\n"
        "🎁 Используй заработанные JAKONI STARS в JAKONI."
    )
    await show_screen(message, uid, text, banner_key="balance")


@dp.message(F.text == "👥 Рефералы")
async def referrals_section(message: Message):
    if not await check_access(message):
        return
    uid = message.from_user.id
    link = await create_start_link(message.bot, str(uid), encode=False)
    async with db() as con:
        cur = await con.execute(
            "SELECT COUNT(*) FROM users WHERE referrer_id=? AND is_active=1", (uid,)
        )
        count = (await cur.fetchone())[0]
        cur = await con.execute("SELECT balance_cents FROM users WHERE user_id=?", (uid,))
        balance = (await cur.fetchone())[0]
    text = (
        "👥 <b>РЕФЕРАЛЬНАЯ ПРОГРАММА</b>\n━━━━━━━━━━━━━━━━━━\n\n"
        "🥇 Первый уровень — <b>12 ⭐</b>\n🥈 Второй уровень — <b>6 ⭐</b>\n"
        "🥉 Третий уровень — <b>3 ⭐</b>\n\n"
        f"👤 Активных приглашённых: <b>{count}</b>\n"
        f"💰 Баланс: <b>{money(balance)}</b>\n\n"
        "🔗 <b>ТВОЯ ССЫЛКА</b>\n"
        f"<code>{html.escape(link)}</code>\n\n📨 Отправляй её друзьям!"
    )
    await show_screen(message, uid, text, banner_key="referrals")


@dp.message(F.text == "🎯 Задания")
async def tasks_section(message: Message):
    if not await check_access(message):
        return
    uid = message.from_user.id
    async with db() as con:
        cur = await con.execute(
            "SELECT COUNT(*) FROM users WHERE referrer_id=? AND is_active=1", (uid,)
        )
        count = (await cur.fetchone())[0]
        cur = await con.execute("SELECT threshold FROM task_claims WHERE user_id=?", (uid,))
        claimed = {row[0] for row in await cur.fetchall()}
    text = (
        "🎯 <b>ЦЕНТР ЗАДАНИЙ JAKONI</b>\n━━━━━━━━━━━━━━━━━━\n\n"
        f"👥 Активных приглашённых: <b>{count}</b>\n\n"
    )
    for threshold, reward in TASKS:
        status = "✅ ВЫПОЛНЕНО" if threshold in claimed else f"⏳ {min(count, threshold)}/{threshold}"
        text += (
            f"🎁 <b>{threshold} приглашённых</b>\n"
            f"💰 Награда: <b>{money(int(reward * 100))}</b>\n"
            f"📊 {status}\n\n"
        )
    text += "━━━━━━━━━━━━━━━━━━\n✨ Награды начисляются автоматически."
    await show_screen(message, uid, text, banner_key="tasks")


@dp.message(F.text == "🛍 Магазин")
async def shop_section(message: Message):
    if not await check_access(message):
        return
    async with db() as con:
        cur = await con.execute("SELECT balance_cents FROM users WHERE user_id=?", (message.from_user.id,))
        balance = (await cur.fetchone())[0]
    await show_screen(
        message, message.from_user.id,
        "🛍 <b>МАГАЗИН JAKONI</b>\n━━━━━━━━━━━━━━━━━━\n\n"
        "🎮 CS2 SKINS\n🎁 TELEGRAM GIFTS\n\n"
        f"💰 Твой баланс: <b>{money(balance)}</b>\n"
        f"🛒 Минимальная стоимость товара: <b>{money(MIN_ORDER_CENTS)}</b>\n\n"
        "Выбери категорию каталога 👇",
        shop_kb(),
        banner_key="shop"
    )


@dp.callback_query(F.data.startswith("shop:"))
async def shop_callbacks(call: CallbackQuery):
    if await is_blocked(call.from_user.id) or not await is_subscribed(call.bot, call.from_user.id):
        await call.answer("Доступ закрыт. Проверь подписку.", show_alert=True)
        return
    action = call.data.split(":", 1)[1]
    if action in ("cs2", "gifts"):
        await send_catalog(call.message, action)
    elif action == "catalog":
        await call.message.answer("🛍 <b>КАТАЛОГ JAKONI</b>\nВыбери категорию:", parse_mode="HTML", reply_markup=shop_kb())
    elif action == "history":
        async with db() as con:
            cur = await con.execute("""
            SELECT id, product_name, price_cents, status, created_at
            FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 15
            """, (call.from_user.id,))
            rows = await cur.fetchall()
        if not rows:
            text = "📦 <b>МОИ ЗАКАЗЫ</b>\n\nУ тебя пока нет заказов."
        else:
            labels = {"pending": "⏳ На рассмотрении", "approved": "✅ Одобрен", "rejected": "❌ Отклонён · возврат выполнен"}
            text = "📦 <b>МОИ ЗАКАЗЫ</b>\n━━━━━━━━━━━━━━━━━━\n\n"
            for oid, name, price, status, date in rows:
                text += f"№{oid} · <b>{html.escape(name)}</b>\n{money(price)} · {labels.get(status, status)}\n<i>{date}</i>\n\n"
        await call.message.answer(text, parse_mode="HTML")
    await call.answer()


@dp.callback_query(F.data.startswith("buy:"))
async def buy_product(call: CallbackQuery):
    if await is_blocked(call.from_user.id) or not await is_subscribed(call.bot, call.from_user.id):
        await call.answer("Доступ закрыт.", show_alert=True)
        return
    try:
        product_id = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        await call.answer("Некорректный товар.", show_alert=True)
        return

    async with db() as con:
        await con.execute("BEGIN IMMEDIATE")
        cur = await con.execute(
            "SELECT name, price_cents, is_active FROM products WHERE id=?", (product_id,)
        )
        product = await cur.fetchone()
        cur = await con.execute("SELECT balance_cents FROM users WHERE user_id=?", (call.from_user.id,))
        user = await cur.fetchone()

        if not product or product[2] != 1:
            await con.rollback()
            await call.answer("Товар больше недоступен.", show_alert=True)
            return
        name, price, _ = product
        if price < MIN_ORDER_CENTS:
            await con.rollback()
            await call.answer("Стоимость товара ниже минимальной суммы заказа.", show_alert=True)
            return
        if not user or user[0] < price:
            await con.rollback()
            await call.answer("Недостаточно средств на балансе.", show_alert=True)
            return

        await con.execute(
            "UPDATE users SET balance_cents=balance_cents-? WHERE user_id=?",
            (price, call.from_user.id)
        )
        cur = await con.execute("""
        INSERT INTO orders(user_id, product_id, product_name, price_cents, status)
        VALUES (?, ?, ?, ?, 'pending')
        """, (call.from_user.id, product_id, name, price))
        order_id = cur.lastrowid
        await con.execute("""
        INSERT INTO ledger(user_id, amount_cents, reason, unique_key)
        VALUES (?, ?, ?, ?)
        """, (call.from_user.id, -price, f"Покупка: {name} · заказ №{order_id}", f"order:{order_id}:debit"))
        await con.commit()

    await call.message.answer(
        f"✅ <b>ЗАКАЗ №{order_id} СОЗДАН</b>\n\n"
        f"🎁 Товар: <b>{html.escape(name)}</b>\n"
        f"💰 Списано: <b>{money(price)}</b>\n"
        "⏳ Статус: на рассмотрении администратора.\n\n"
        "Если заказ отклонят, деньги автоматически вернутся на баланс.",
        parse_mode="HTML"
    )
    for admin_id in ADMIN_IDS:
        try:
            await call.bot.send_message(
                admin_id,
                f"🛒 <b>НОВЫЙ ЗАКАЗ №{order_id}</b>\n"
                f"Пользователь: <code>{call.from_user.id}</code>\n"
                f"Товар: <b>{html.escape(name)}</b>\nЦена: <b>{money(price)}</b>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="✅ Одобрить", callback_data=f"order:approve:{order_id}"),
                    InlineKeyboardButton(text="❌ Отклонить", callback_data=f"order:reject:{order_id}")
                ]])
            )
        except Exception:
            logging.exception("Could not notify admin %s", admin_id)
    await call.answer("Заказ оформлен!")


@dp.message(F.text == "🎮 Мини-игры")
async def games_section(message: Message):
    if not await check_access(message):
        return
    text = "🎮 <b>ИГРОВОЙ РАЗДЕЛ JAKONI</b>\n\nОткрой JAKONI APP — там находятся Кейсы, Апгрейд и Мины. Игровые ставки и случайные выплаты предметов включим только после проверки правил и экономики проекта."
    await show_screen(message, message.from_user.id, text)


async def check_callback_access(call: CallbackQuery):
    if await is_blocked(call.from_user.id) or not await is_subscribed(call.bot, call.from_user.id):
        await call.answer("Доступ закрыт. Проверь подписку.", show_alert=True)
        return False
    return True


@dp.callback_query(F.data == "nav:home")
async def nav_home(call: CallbackQuery):
    try:
        await call.message.delete()
    except Exception:
        pass
    await main_menu(call.message)
    await call.answer()


@dp.message(F.text == "👤 Мой профиль")
async def profile_section(message: Message):
    if not await check_access(message):
        return
    uid = message.from_user.id
    async with db() as con:
        cur = await con.execute(
            "SELECT balance_cents, total_earned_cents, created_at FROM users WHERE user_id=?", (uid,)
        )
        balance, earned, created = await cur.fetchone()
        cur = await con.execute(
            "SELECT COUNT(*) FROM users WHERE referrer_id=? AND is_active=1", (uid,)
        )
        referrals = (await cur.fetchone())[0]
    username = "@" + html.escape(message.from_user.username) if message.from_user.username else "Не указан"
    text = (
        "👤 <b>МОЙ ПРОФИЛЬ</b>\n━━━━━━━━━━━━━━━━━━\n\n"
        f"🆔 ID: <code>{uid}</code>\n📱 Username: {username}\n📅 Регистрация: {created}\n\n"
        f"💎 Баланс: <b>{money(balance)}</b>\n📈 Всего начислено: <b>{money(earned)}</b>\n"
        f"👥 Активных приглашённых: <b>{referrals}</b>\n\n💜 Спасибо, что выбираешь JAKONI!"
    )
    await show_screen(message, uid, text, banner_key="profile")


@dp.message(F.text == "🏆 Топ участников")
async def top_section(message: Message):
    if not await check_access(message):
        return
    async with db() as con:
        cur = await con.execute("""
        SELECT u.first_name, u.username, COUNT(r.user_id) AS total
        FROM users u JOIN users r ON r.referrer_id=u.user_id
        WHERE r.is_active=1 GROUP BY u.user_id ORDER BY total DESC LIMIT 10
        """)
        rows = await cur.fetchall()
    text = "🏆 <b>ТОП УЧАСТНИКОВ JAKONI</b>\n━━━━━━━━━━━━━━━━━━\n\n"
    medals = ["🥇", "🥈", "🥉"]
    if not rows:
        text += "<i>Пока рейтинг пуст.</i>"
    for i, (first_name, username, total) in enumerate(rows):
        name = html.escape(username or first_name or "Участник")
        text += f"{medals[i] if i < 3 else str(i + 1) + '.'} <b>{name}</b> — 👥 {total}\n\n"
    text += "━━━━━━━━━━━━━━━━━━\n🚀 Приглашай друзей и попадай в рейтинг!"
    await show_screen(message, message.from_user.id, text, banner_key="top")


# -------------------------
# Промокоды и чеки
# -------------------------

def parse_stars_cents(raw):
    value = Decimal(str(raw).replace(',', '.'))
    if not value.is_finite() or value <= 0:
        raise ValueError("Сумма должна быть больше нуля")
    cents = value * 100
    if cents != cents.to_integral_value():
        raise ValueError("Максимум два знака после запятой")
    return int(cents)


def normalize_code(raw):
    code = re.sub(r"[^A-Z0-9_-]", "", raw.upper())
    if not 3 <= len(code) <= 32:
        raise ValueError("Код должен содержать от 3 до 32 символов: латинские буквы, цифры, _ или -")
    return code


async def create_reward_code(code, kind, total_cents, uses, admin_id):
    if not 1 <= uses <= 100000:
        raise ValueError("Количество активаций должно быть от 1 до 100000")
    if total_cents < uses:
        raise ValueError("Общая сумма слишком мала: на каждую активацию должен приходиться минимум 1 копейка")
    reward_cents, remainder = divmod(total_cents, uses)
    async with db() as con:
        await con.execute("""
            INSERT INTO promo_codes(code,kind,total_cents,reward_cents,remainder_cents,max_uses,created_by)
            VALUES(?,?,?,?,?,?,?)
        """, (code, kind, total_cents, reward_cents, remainder, uses, admin_id))
        await con.commit()
    return reward_cents, remainder


async def activate_reward_code(user_id, raw_code):
    code = normalize_code(raw_code)
    async with db() as con:
        await con.execute("BEGIN IMMEDIATE")
        cur = await con.execute("""
            SELECT kind,total_cents,reward_cents,remainder_cents,max_uses,used_count,is_active
            FROM promo_codes WHERE code=?
        """, (code,))
        row = await cur.fetchone()
        if not row:
            await con.rollback()
            return False, "❌ Такой промокод или чек не найден."
        kind, total, reward, remainder, max_uses, used, active = row
        if not active:
            await con.rollback()
            return False, "⛔ Этот промокод/чек отключён администратором."
        if used >= max_uses:
            await con.rollback()
            return False, "⌛ Все активации этого промокода/чека уже использованы."
        cur = await con.execute("SELECT 1 FROM promo_activations WHERE code=? AND user_id=?", (code, user_id))
        if await cur.fetchone():
            await con.rollback()
            return False, "⚠️ Ты уже активировал этот код. Повторная активация невозможна."
        amount = reward + (1 if used < remainder else 0)
        cur = await con.execute("SELECT 1 FROM users WHERE user_id=?", (user_id,))
        if not await cur.fetchone():
            await con.rollback()
            return False, "Сначала нажми /start, затем активируй код."
        await con.execute("INSERT INTO promo_activations(code,user_id,amount_cents) VALUES(?,?,?)", (code,user_id,amount))
        await con.execute("UPDATE promo_codes SET used_count=used_count+1 WHERE code=?", (code,))
        await con.execute("INSERT INTO ledger(user_id,amount_cents,reason,unique_key) VALUES(?,?,?,?)",
                          (user_id, amount, f"Активация {'чека' if kind == 'check' else 'промокода'} {code}", f"promo:{code}:{user_id}"))
        await con.execute("UPDATE users SET balance_cents=balance_cents+?,total_earned_cents=total_earned_cents+? WHERE user_id=?",
                          (amount, amount, user_id))
        await con.commit()
    return True, f"🎉 Код <b>{html.escape(code)}</b> активирован!\n\n💰 Начислено: <b>{money(amount)}</b> на твой баланс."


@dp.message(F.text == "🎟 Промокод / чек")
async def promo_entry(message: Message):
    if not await check_access(message):
        return
    WAITING_PROMO_CODE.add(message.from_user.id)
    await show_screen(message, message.from_user.id,
        "🎟 <b>АКТИВАЦИЯ ПРОМОКОДА ИЛИ ЧЕКА</b>\n━━━━━━━━━━━━━━━━━━\n\n"
        "Отправь код следующим сообщением.\n\n"
        "Один пользователь может активировать каждый код только один раз.",
        InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="promo:cancel")]]))


@dp.callback_query(F.data == "promo:cancel")
async def promo_cancel(call: CallbackQuery):
    WAITING_PROMO_CODE.discard(call.from_user.id)
    await call.answer("Отменено")
    try:
        await call.message.delete()
    except Exception:
        pass
    await call.bot.send_message(
        call.from_user.id,
        "💜 <b>JAKONI</b>\nВыбери нужный раздел в меню 👇",
        parse_mode="HTML", reply_markup=main_keyboard()
    )


@dp.message(Command("activate"))
async def activate_command(message: Message):
    if not await check_access(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Используй: <code>/activate КОД</code>", parse_mode="HTML")
        return
    try:
        ok, response = await activate_reward_code(message.from_user.id, parts[1].strip())
    except ValueError as exc:
        await message.answer(f"⚠️ {html.escape(str(exc))}")
        return
    await message.answer(response, parse_mode="HTML")


@dp.message(lambda m: bool(m.from_user and m.from_user.id in WAITING_PROMO_CODE))
async def receive_promo_code(message: Message):
    uid = message.from_user.id
    if not await check_access(message):
        return
    raw = (message.text or "").strip()
    if not raw:
        await message.answer("Отправь текстовый код или нажми /cancel.")
        return
    try:
        ok, response = await activate_reward_code(uid, raw)
    except ValueError as exc:
        await message.answer(f"⚠️ {html.escape(str(exc))}")
        return
    WAITING_PROMO_CODE.discard(uid)
    await message.answer(response, parse_mode="HTML")


@dp.message(Command("createpromo"))
async def admin_create_promo(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 4:
        await message.answer("Формат: <code>/createpromo КОД СУММА_ЗА_АКТИВАЦИЮ КОЛИЧЕСТВО</code>\nПример: <code>/createpromo JAKONI10 10 100</code>", parse_mode="HTML")
        return
    try:
        code = normalize_code(parts[1])
        reward = parse_stars_cents(parts[2])
        uses = int(parts[3])
        total = reward * uses
        await create_reward_code(code, "promo", total, uses, message.from_user.id)
    except (ValueError, aiosqlite.IntegrityError) as exc:
        await message.answer(f"❌ Не удалось создать промокод: {html.escape(str(exc))}")
        return
    await message.answer(f"✅ Промокод <code>{code}</code> создан.\nНаграда: {money(reward)} за активацию.\nАктиваций: {uses}.", parse_mode="HTML")


@dp.message(Command("createcheck"))
async def admin_create_check(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) not in (3, 4):
        await message.answer("Формат: <code>/createcheck ОБЩАЯ_СУММА КОЛИЧЕСТВО_АКТИВАЦИЙ [КОД]</code>\nПример: <code>/createcheck 500 50 JAKONI500</code>", parse_mode="HTML")
        return
    try:
        total = parse_stars_cents(parts[1])
        uses = int(parts[2])
        code = normalize_code(parts[3]) if len(parts) == 4 else "CHK" + secrets.token_hex(5).upper()
        reward, remainder = await create_reward_code(code, "check", total, uses, message.from_user.id)
    except (ValueError, aiosqlite.IntegrityError) as exc:
        await message.answer(f"❌ Не удалось создать чек: {html.escape(str(exc))}")
        return
    note = f"\nОстаток {money(remainder)} распределится по +0.01 ⭐ первым активациям." if remainder else ""
    await message.answer(f"🧾 <b>ЧЕК СОЗДАН</b>\n\nКод: <code>{code}</code>\nОбщий бюджет: <b>{money(total)}</b>\nАктиваций: <b>{uses}</b>\nНа одну активацию: <b>{money(reward)}</b>{note}\n\nПередай этот код участникам.", parse_mode="HTML")


@dp.message(Command("check"))
async def admin_create_shareable_check(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) not in (2, 3):
        await message.answer(
            "Формат: <code>/check СУММА [КОЛИЧЕСТВО_АКТИВАЦИЙ]</code>\n"
            "Примеры: <code>/check 100</code> или <code>/check 500 50</code>",
            parse_mode="HTML"
        )
        return
    try:
        total = parse_stars_cents(parts[1])
        uses = int(parts[2]) if len(parts) == 3 else 1
        code = "CHK" + secrets.token_hex(5).upper()
        reward, remainder = await create_reward_code(code, "check", total, uses, message.from_user.id)
        me = await message.bot.get_me()
        link = f"https://t.me/{me.username}?start=check_{code}"
    except (ValueError, aiosqlite.IntegrityError) as exc:
        await message.answer(f"❌ Не удалось создать чек: {html.escape(str(exc))}")
        return
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎁 Активировать чек JAKONI", url=link)]
    ])
    await message.answer(
        "🎁 <b>ПОДАРОЧНЫЙ ЧЕК JAKONI</b>\n━━━━━━━━━━━━━━━━━━\n\n"
        f"💰 Общая сумма: <b>{money(total)}</b>\n"
        f"🎟 Активаций: <b>{uses}</b>\n"
        f"👤 На одного: <b>{money(reward)}</b>\n\n"
        "Нажми кнопку ниже, чтобы активировать чек. Каждый пользователь может получить его один раз.",
        parse_mode="HTML", reply_markup=markup
    )


@dp.message(Command("promos"))
async def admin_promos(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db() as con:
        cur = await con.execute("SELECT code,kind,total_cents,reward_cents,remainder_cents,max_uses,used_count,is_active FROM promo_codes ORDER BY created_at DESC LIMIT 30")
        rows = await cur.fetchall()
    if not rows:
        await message.answer("Промокодов и чеков пока нет.")
        return
    lines = ["🎟 <b>ПРОМОКОДЫ И ЧЕКИ</b>"]
    for code,kind,total,reward,rem,max_uses,used,active in rows:
        lines.append(f"\n<code>{html.escape(code)}</code> · {'чек' if kind == 'check' else 'промо'}\n💰 {money(total)} · {used}/{max_uses} · {'🟢 активен' if active else '🔴 выключен'}")
    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("disablepromo"))
async def admin_disable_promo(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2:
        await message.answer("Используй: <code>/disablepromo КОД</code>", parse_mode="HTML")
        return
    try:
        code = normalize_code(parts[1])
    except ValueError as exc:
        await message.answer(str(exc))
        return
    async with db() as con:
        cur = await con.execute("UPDATE promo_codes SET is_active=0 WHERE code=?", (code,))
        await con.commit()
    await message.answer("✅ Код отключён." if cur.rowcount else "Код не найден.")


# -------------------------
# Резервная копия SQLite
# -------------------------

@dp.message(Command("backup"))
async def backup_database(message: Message):
    """Create a consistent SQLite snapshot and send it only to an admin."""
    if not message.from_user or not is_admin(message.from_user.id):
        return

    source_path = DB_PATH.resolve()
    if not source_path.is_file():
        await message.answer(
            "❌ Файл базы данных не найден по текущему пути:\n"
            f"<code>{html.escape(str(source_path))}</code>\n\n"
            "Ничего не создавалось и данные не изменялись.",
            parse_mode="HTML"
        )
        return

    backup_path = None
    try:
        # SQLite backup API safely copies a live database, including committed WAL data.
        with tempfile.NamedTemporaryFile(prefix="jakoni_backup_", suffix=".sqlite3", delete=False) as tmp:
            backup_path = Path(tmp.name)

        with sqlite3.connect(f"file:{source_path.as_posix()}?mode=ro", uri=True, timeout=30) as source:
            with sqlite3.connect(str(backup_path), timeout=30) as destination:
                source.backup(destination)
                check = destination.execute("PRAGMA integrity_check").fetchone()
                if not check or check[0] != "ok":
                    raise RuntimeError(f"SQLite integrity_check: {check[0] if check else 'no result'}")

        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S_UTC")
        filename = f"jakoni_backup_{timestamp}.sqlite3"
        await message.answer_document(
            document=FSInputFile(str(backup_path), filename=filename),
            caption=(
                "✅ <b>Резервная копия базы JAKONI создана</b>\n\n"
                f"📦 Размер: <b>{backup_path.stat().st_size / 1024 / 1024:.2f} МБ</b>\n"
                "🔒 Проверка целостности SQLite: OK\n"
                "Храни этот файл в надёжном месте. В нём содержатся данные пользователей и балансы."
            ),
            parse_mode="HTML"
        )
    except Exception as exc:
        logging.exception("SQLite backup failed")
        await message.answer(
            "❌ Не удалось создать резервную копию.\n"
            f"Причина: <code>{html.escape(type(exc).__name__ + ': ' + str(exc))}</code>\n"
            "Исходная база не изменялась.",
            parse_mode="HTML"
        )
    finally:
        if backup_path is not None:
            try:
                backup_path.unlink(missing_ok=True)
            except Exception:
                logging.warning("Could not remove temporary SQLite backup: %s", backup_path)



# -------------------------
# Восстановление базы SQLite
# -------------------------

@dp.message(Command("restore"))
async def restore_database_start(message: Message):
    if not message.from_user or not is_admin(message.from_user.id):
        return
    volume_mount = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
    default_restore_path = (
        Path(volume_mount) / "restore.sqlite3"
        if volume_mount else DB_PATH.parent / "restore.sqlite3"
    )
    volume_restore_path = Path(os.getenv(
        "RESTORE_FILE_PATH", str(default_restore_path)
    )).expanduser()

    # Optional one-time download from Google Drive (RESTORE_FILE_URL).
    # Supports the standard Drive share URL and the newer usercontent download endpoint.
    restore_url = os.getenv("RESTORE_FILE_URL", "").strip()
    if restore_url and not volume_restore_path.is_file():
        try:
            from urllib.parse import urlsplit, parse_qs
            volume_restore_path.parent.mkdir(parents=True, exist_ok=True)
            await message.answer("Скачиваю резервную копию с Google Drive в Railway Volume...")
            timeout = aiohttp.ClientTimeout(total=900, connect=30, sock_read=180)
            file_id_match = re.search(r"(?:/d/|[?&]id=)([A-Za-z0-9_-]{10,})", restore_url)
            file_id = file_id_match.group(1) if file_id_match else ""
            candidates = [restore_url]
            if file_id:
                candidates.insert(0, f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t")
                candidates.append(f"https://drive.google.com/uc?export=download&id={file_id}&confirm=t")

            downloaded_ok = False
            async with aiohttp.ClientSession(timeout=timeout, cookie_jar=aiohttp.CookieJar()) as session:
                last_reason = "Google Drive вернул страницу HTML вместо файла."
                for candidate in candidates:
                    # Try the direct endpoint, then honor Drive's confirmation cookie/token.
                    async with session.get(candidate, allow_redirects=True) as response:
                        response.raise_for_status()
                        content_type = response.headers.get("Content-Type", "").lower()
                        if "text/html" not in content_type:
                            with volume_restore_path.open("wb") as out:
                                async for chunk in response.content.iter_chunked(1024 * 1024):
                                    out.write(chunk)
                            downloaded_ok = True
                            break
                        page = await response.text()
                        token = ""
                        for cookie in session.cookie_jar:
                            if cookie.key.startswith("download_warning"):
                                token = cookie.value
                                break
                        if not token:
                            patterns = [
                                r'name="confirm"\s+value="([^"]+)"',
                                r'[?&]confirm=([0-9A-Za-z_-]+)',
                                r'confirm=([0-9A-Za-z_-]+)',
                            ]
                            for pattern in patterns:
                                found = re.search(pattern, page)
                                if found:
                                    token = found.group(1)
                                    break
                        if token:
                            parts = urlsplit(candidate)
                            query = parse_qs(parts.query)
                            query["confirm"] = [token]
                            from urllib.parse import urlencode, urlunsplit
                            retry_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query, doseq=True), parts.fragment))
                            async with session.get(retry_url, allow_redirects=True) as retry:
                                retry.raise_for_status()
                                retry_type = retry.headers.get("Content-Type", "").lower()
                                if "text/html" not in retry_type:
                                    with volume_restore_path.open("wb") as out:
                                        async for chunk in retry.content.iter_chunked(1024 * 1024):
                                            out.write(chunk)
                                    downloaded_ok = True
                                    break
                                last_reason = "Google Drive продолжает возвращать страницу подтверждения, а не файл."
                        else:
                            last_reason = "Google Drive вернул HTML-страницу без токена подтверждения. Проверь доступ к файлу."
            if not downloaded_ok:
                raise RuntimeError(last_reason)

            with volume_restore_path.open("rb") as downloaded:
                if downloaded.read(16) != b"SQLite format 3\x00":
                    volume_restore_path.unlink(missing_ok=True)
                    raise RuntimeError("Скачанный файл не распознан как SQLite. Восстановление не выполнялось.")
        except Exception as exc:
            try:
                volume_restore_path.unlink(missing_ok=True)
            except Exception:
                pass
            logging.exception("Google Drive restore download failed")
            await message.answer(
                "❌ Не удалось скачать резервную копию. База не изменялась.\n"
                f"Причина: <code>{html.escape(type(exc).__name__ + ': ' + str(exc))}</code>",
                parse_mode="HTML"
            )
            return

    if volume_restore_path.is_file():
        await message.answer(
            "Найдена база в Railway Volume. Начинаю проверку и восстановление..."
        )
        await restore_database_from_path(message, volume_restore_path)
        return
    WAITING_DATABASE_RESTORE.add(message.from_user.id)
    await message.answer(
        "⚠️ <b>Восстановление базы данных</b>\n\n"
        "Файл для восстановления не найден в Railway Volume.\n"
        f"Путь: <code>{html.escape(str(volume_restore_path))}</code>\n\n"
        "Загрузи файл SQLite в это место и повтори /restore. "
        "Либо отправь файл сюда (до 20 МБ).\n"
        "Для отмены отправь /cancelrestore.",
        parse_mode="HTML"
    )


@dp.message(Command("cancelrestore"))
async def restore_database_cancel(message: Message):
    if message.from_user:
        WAITING_DATABASE_RESTORE.discard(message.from_user.id)
    await message.answer("Восстановление отменено.")


async def restore_database_from_path(message: Message, source_path: Path):
    WAITING_DATABASE_RESTORE.discard(message.from_user.id)
    incoming_path = Path(source_path)
    candidate_path = None
    safety_path = None
    replaced = False
    try:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)

        # SQLite file signature check before opening it.
        with incoming_path.open("rb") as f:
            if f.read(16) != b"SQLite format 3\x00":
                raise ValueError("Файл не является корректной базой SQLite.")

        with sqlite3.connect(f"file:{incoming_path.as_posix()}?mode=ro", uri=True, timeout=30) as candidate:
            candidate.row_factory = sqlite3.Row
            integrity = candidate.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                raise ValueError("Проверка целостности SQLite не пройдена.")
            candidate_tables = {
                row[0] for row in candidate.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            required_tables = {"users", "ledger", "products", "user_inventory"}
            missing = required_tables - candidate_tables
            if missing:
                raise ValueError(
                    "База не совместима с этим проектом. Не найдены таблицы: "
                    + ", ".join(sorted(missing))
                )
            # Ensure the essential user table has the expected identity field.
            user_columns = {
                row[1] for row in candidate.execute("PRAGMA table_info(users)").fetchall()
            }
            if "user_id" not in user_columns:
                raise ValueError("В таблице users отсутствует обязательное поле user_id.")

        # Make a standalone candidate copy and normalize its journal mode.
        # Create the replacement file beside the live DB so os.replace stays
        # on the same filesystem (important when DB_PATH is on a Railway Volume).
        with tempfile.NamedTemporaryFile(
            prefix="jakoni_restore_ready_", suffix=".sqlite3",
            dir=str(DB_PATH.parent.resolve()), delete=False
        ) as tmp:
            candidate_path = Path(tmp.name)
        with sqlite3.connect(str(incoming_path), timeout=30) as src:
            with sqlite3.connect(str(candidate_path), timeout=30) as dst:
                src.backup(dst)
                dst.execute("PRAGMA journal_mode=DELETE")
                dst.commit()
                check = dst.execute("PRAGMA integrity_check").fetchone()
                if not check or check[0] != "ok":
                    raise RuntimeError("Повторная проверка восстановленной копии не пройдена.")

        # Preserve the live database before replacing it.
        if DB_PATH.exists():
            # Keep rollback snapshot on the same mounted filesystem as DB_PATH.
            with tempfile.NamedTemporaryFile(
                prefix="jakoni_before_restore_", suffix=".sqlite3",
                dir=str(DB_PATH.parent.resolve()), delete=False
            ) as tmp:
                safety_path = Path(tmp.name)
            with sqlite3.connect(f"file:{DB_PATH.resolve().as_posix()}?mode=ro", uri=True, timeout=30) as src:
                with sqlite3.connect(str(safety_path), timeout=30) as dst:
                    src.backup(dst)
                    check = dst.execute("PRAGMA integrity_check").fetchone()
                    if not check or check[0] != "ok":
                        raise RuntimeError("Не удалось создать контрольную копию текущей базы.")

        # Flush WAL for the current DB, then replace the main database atomically.
        if DB_PATH.exists():
            with sqlite3.connect(str(DB_PATH), timeout=30) as live:
                live.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        os.replace(candidate_path, DB_PATH)
        candidate_path = None
        replaced = True
        # The restored file is a self-contained DELETE-journal database.
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(DB_PATH) + suffix)
            try:
                sidecar.unlink(missing_ok=True)
            except OSError:
                logging.warning("Could not remove SQLite sidecar %s", sidecar)

        await message.answer(
            "✅ <b>База данных успешно восстановлена</b>\n\n"
            "Проверка целостности: OK\n"
            "Совместимость с проектом: OK\n"
            "Текущая база перед заменой сохранена во временную копию.\n\n"
            "Если Mini App или бот уже держат открытые соединения, перезапусти сервис Railway, "
            "чтобы все процессы гарантированно подключились к восстановленной базе.",
            parse_mode="HTML"
        )
    except Exception as exc:
        logging.exception("SQLite restore failed")
        if replaced and safety_path and safety_path.exists():
            try:
                os.replace(safety_path, DB_PATH)
                safety_path = None
            except Exception:
                logging.exception("Could not roll back database after restore failure")
        await message.answer(
            "❌ <b>Не удалось восстановить базу данных.</b>\n"
            "Текущая база не должна быть затронута; если замена уже началась, выполнена попытка отката.\n"
            f"Причина: <code>{html.escape(type(exc).__name__ + ': ' + str(exc))}</code>",
            parse_mode="HTML"
        )
    finally:
        for path in (candidate_path,):
            if path:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        # Keep the safety snapshot only if a restore failed and rollback was not possible.
        if safety_path:
            try:
                safety_path.unlink(missing_ok=True)
            except OSError:
                pass


@dp.message(F.document)
async def restore_database_document(message: Message):
    if not message.from_user or not is_admin(message.from_user.id):
        return
    if message.from_user.id not in WAITING_DATABASE_RESTORE:
        return
    document = message.document
    filename = (document.file_name or "").lower()
    if not filename.endswith((".sqlite3", ".sqlite", ".db")):
        await message.answer("❌ Нужен файл базы данных с расширением .sqlite3, .sqlite или .db.")
        return
    if document.file_size and document.file_size > 20 * 1024 * 1024:
        await message.answer(
            "❌ Через Telegram Bot API можно скачать файл максимум 20 МБ. "
            "Для большего файла загрузи его в Railway Volume и повтори /restore."
        )
        return
    with tempfile.NamedTemporaryFile(
        prefix="jakoni_restore_upload_", suffix=Path(filename).suffix, delete=False
    ) as tmp:
        temp_path = Path(tmp.name)
    try:
        await message.bot.download(document, destination=temp_path)
        await restore_database_from_path(message, temp_path)
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass




# -------------------------
# Админ-панель
# -------------------------

@dp.message(Command("admin"))
async def admin_panel(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(
        "👑 <b>JAKONI · ПАНЕЛЬ АДМИНИСТРАТОРА</b>\n\n"
        "Добавление товара:\n"
        "<code>/addproduct cs2 | Название | Цена | Описание</code>\n"
        "<code>/addproduct gifts | Название | Цена | Описание</code>\n\n"
        "Фото товара:\n<code>/setphoto ID_товара</code>, затем отправь фото.\n\n"
        "Баннеры разделов (команда, затем отправь фото):\n"
        "<code>/setbanner home|balance|referrals|tasks|shop|profile|top</code>\n"
        "Удалить товар: <code>/delproduct ID</code>\n"
        "Заблокировать: <code>/block USER_ID причина</code>\n"
        "Разблокировать: <code>/unblock USER_ID</code>\n"
        "Статистика: <code>/stats</code>\n"
        "Рассылка: кнопка «📣 Рассылка» — отправь одно сообщение, затем проверь и подтверди запуск.\n"
        "Получить file_id премиум-стикера для Mini App: <code>/stickerid</code>, затем отправь стикер.\n"
        "Резервная копия базы: <code>/backup</code> (файл придёт только администратору)\nВосстановить базу: <code>/restore</code> (файл restore.sqlite3 в Railway Volume или отправка файла до 20 МБ)\n\n"
        "Промокод: <code>/createpromo КОД СУММА_ЗА_АКТИВАЦИЮ КОЛИЧЕСТВО</code>\n"
        "Чек: <code>/createcheck ОБЩАЯ_СУММА КОЛИЧЕСТВО [КОД]</code>\n"
        "Список: <code>/promos</code> · Отключить: <code>/disablepromo КОД</code>",
        parse_mode="HTML", reply_markup=admin_keyboard()
    )


@dp.callback_query(F.data.startswith("adm:"))
async def admin_callbacks(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return
    action = call.data.split(":")[1]
    if action == "broadcast":
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="👥 Вся база пользователей", callback_data="adm:broadcast_target:all")],
            [InlineKeyboardButton(text="🟢 Активные за 7 дней", callback_data="adm:broadcast_target:active_7d")],
            [InlineKeyboardButton(text="Отмена", callback_data="adm:broadcast_cancel")]
        ])
        await call.message.answer('📣 <b>Создание рассылки</b>\nВыбери аудиторию. Затем отправь одно сообщение: текст с форматированием, премиум-стикер, фото, видео, GIF или другой контент Telegram.', reply_markup=kb, parse_mode='HTML')
        await call.answer()
    elif call.data.startswith("adm:broadcast_target:"):
        target = call.data.rsplit(':', 1)[-1]
        if target not in ('all', 'active_7d'):
            await call.answer('Неизвестная аудитория', show_alert=True); return
        WAITING_BROADCAST_CONTENT[call.from_user.id] = target
        await call.message.answer('✍️ Отправь одно сообщение для рассылки. Telegram сохранит форматирование, ссылки, премиум-стикер и вложение. Для отмены — /cancel.')
        await call.answer()
    elif call.data.startswith("adm:broadcast_button_add:"):
        campaign_id = int(call.data.rsplit(':', 1)[-1])
        async with db() as con:
            cur = await con.execute("SELECT status FROM app_broadcasts WHERE id=?", (campaign_id,))
            row = await cur.fetchone()
        if not row or row[0] != "draft":
            await call.answer("Черновик уже нельзя редактировать.", show_alert=True)
            return
        buttons = await get_broadcast_buttons(campaign_id)
        if len(buttons) >= 20:
            await call.answer("Достигнут лимит в 20 кнопок.", show_alert=True)
            return
        WAITING_BROADCAST_BUTTON[call.from_user.id] = {"campaign_id": campaign_id, "step": "text"}
        await call.message.answer("✍️ Отправь текст новой кнопки (до 64 символов). Для отмены — /cancel.")
        await call.answer()
    elif call.data.startswith("adm:broadcast_button_style:"):
        parts = call.data.split(":")
        if len(parts) != 4:
            await call.answer("Некорректный выбор цвета.", show_alert=True)
            return
        style, campaign_id = parts[2], int(parts[3])
        state = WAITING_BROADCAST_BUTTON.get(call.from_user.id)
        if not state or state.get("campaign_id") != campaign_id or state.get("step") != "style":
            await call.answer("Сначала добавь текст и ссылку кнопки.", show_alert=True)
            return
        buttons = await get_broadcast_buttons(campaign_id)
        buttons.append({"text": state["text"], "url": state["url"], "style": None if style == "none" else style})
        async with db() as con:
            await con.execute("UPDATE app_broadcasts SET buttons_json=? WHERE id=? AND status='draft'", (json.dumps(buttons, ensure_ascii=False), campaign_id))
            await con.commit()
        WAITING_BROADCAST_BUTTON.pop(call.from_user.id, None)
        await call.message.answer(f"✅ Кнопка «{html.escape(state['text'])}» добавлена.")
        await broadcast_button_prompt(call.message, campaign_id)
        await call.answer("Кнопка сохранена")
    elif call.data.startswith("adm:broadcast_button_done:"):
        campaign_id = int(call.data.rsplit(':', 1)[-1])
        buttons = await get_broadcast_buttons(campaign_id)
        await call.message.answer(f"✅ Настройка кнопок завершена. Добавлено кнопок: {len(buttons)}. Ниже можно проверить рассылку себе и запустить её.")
        # Present standard draft actions; sending test also includes the configured keyboard.
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🧪 Тест себе", callback_data=f"adm:broadcast_test:{campaign_id}")],
            [InlineKeyboardButton(text="🚀 Запустить рассылку", callback_data=f"adm:broadcast_start:{campaign_id}")],
            [InlineKeyboardButton(text="❌ Отменить черновик", callback_data=f"adm:broadcast_cancel:{campaign_id}")]
        ])
        await call.message.answer("Проверь исходное сообщение и нажми тест или запуск.", reply_markup=kb)
        await call.answer()
    elif call.data.startswith("adm:broadcast_test:"):
        try:
            campaign_id = int(call.data.rsplit(':', 1)[-1])
            async with db() as con:
                cur = await con.execute('SELECT source_chat_id,source_message_id,buttons_json FROM app_broadcasts WHERE id=?', (campaign_id,))
                source = await cur.fetchone()
            if not source or not source[0] or not source[1]:
                raise ValueError('Не найдено исходное сообщение')
            try:
                test_buttons = json.loads(source[2] or "[]")
            except (TypeError, ValueError):
                test_buttons = []
            await call.bot.copy_message(chat_id=call.from_user.id, from_chat_id=int(source[0]), message_id=int(source[1]), reply_markup=build_broadcast_keyboard(test_buttons))
            await call.answer('Тест отправлен тебе в личные сообщения')
        except Exception as exc:
            await call.answer(str(exc)[:180], show_alert=True)
    elif call.data.startswith("adm:broadcast_cancel:"):
        WAITING_BROADCAST_BUTTON.pop(call.from_user.id, None)
        try:
            campaign_id = int(call.data.rsplit(':', 1)[-1])
            async with db() as con:
                await con.execute("UPDATE app_broadcasts SET status='cancelled' WHERE id=? AND status='draft'", (campaign_id,))
                await con.commit()
        except Exception:
            pass
        await call.answer('Черновик отменён')
        await call.message.answer('Черновик рассылки отменён.')
    elif call.data == "adm:broadcast_cancel":
        WAITING_BROADCAST_CONTENT.pop(call.from_user.id, None)
        await call.answer('Отменено')
        await call.message.answer('Создание рассылки отменено.')
    elif call.data.startswith("adm:broadcast_start:"):
        try:
            campaign_id = int(call.data.rsplit(':', 1)[-1])
            total = await start_bot_broadcast(call.bot, campaign_id)
            await call.message.answer(f'🚀 Рассылка #{campaign_id} запущена. Получателей: {total}. Прогресс доступен в истории рассылок Mini App.')
            await call.answer('Рассылка запущена')
        except Exception as exc:
            await call.answer(str(exc)[:180], show_alert=True)
    elif action == "close":
        await call.message.delete()
    elif action == "stats":
        async with db() as con:
            cur = await con.execute("SELECT COUNT(*), SUM(is_active) FROM users")
            users, active = await cur.fetchone()
            cur = await con.execute("SELECT COUNT(*) FROM orders")
            orders = (await cur.fetchone())[0]
            cur = await con.execute("SELECT COUNT(*) FROM orders WHERE status='pending'")
            pending = (await cur.fetchone())[0]
            cur = await con.execute("SELECT COUNT(*) FROM products WHERE is_active=1")
            products = (await cur.fetchone())[0]
        await call.message.answer(
            f"📊 <b>СТАТИСТИКА JAKONI</b>\n\n👥 Пользователей: {users or 0}\n"
            f"✅ Активных: {active or 0}\n🛍 Товаров: {products}\n"
            f"📦 Заказов: {orders}\n⏳ Ожидают: {pending}", parse_mode="HTML"
        )
    elif action == "products":
        async with db() as con:
            cur = await con.execute(
                "SELECT id, name, price_cents, is_active FROM products ORDER BY id DESC LIMIT 30"
            )
            rows = await cur.fetchall()
        text = "🛍 <b>ТОВАРЫ</b>\n\n"
        text += "\n".join(
            f"#{pid} · {html.escape(name)} · {money(price)} · {'🟢' if active else '🔴'}"
            for pid, name, price, active in rows
        ) or "Товаров пока нет."
        await call.message.answer(text, parse_mode="HTML")
    elif action == "orders":
        async with db() as con:
            cur = await con.execute("""
            SELECT id, user_id, product_name, price_cents FROM orders
            WHERE status='pending' ORDER BY id ASC LIMIT 15
            """)
            rows = await cur.fetchall()
        if not rows:
            await call.message.answer("📦 Нет заказов, ожидающих обработки.")
        for oid, uid, name, price in rows:
            await call.message.answer(
                f"🛒 <b>ЗАКАЗ №{oid}</b>\nID: <code>{uid}</code>\n"
                f"{html.escape(name)} · {money(price)}",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="✅ Одобрить", callback_data=f"order:approve:{oid}"),
                    InlineKeyboardButton(text="❌ Отклонить", callback_data=f"order:reject:{oid}")
                ]])
            )
    await call.answer()


@dp.callback_query(F.data.startswith("order:"))
async def process_order(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return
    _, action, order_id_raw = call.data.split(":")
    order_id = int(order_id_raw)

    async with db() as con:
        await con.execute("BEGIN IMMEDIATE")
        cur = await con.execute(
            "SELECT user_id, product_name, price_cents, status FROM orders WHERE id=?", (order_id,)
        )
        row = await cur.fetchone()
        if not row:
            await con.rollback()
            await call.answer("Заказ не найден.", show_alert=True)
            return
        uid, name, price, status = row
        if status != "pending":
            await con.rollback()
            await call.answer("Этот заказ уже обработан.", show_alert=True)
            return

        if action == "approve":
            await con.execute(
                "UPDATE orders SET status='approved', updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (order_id,)
            )
            result_text = "✅ Заказ одобрен."
            user_text = f"✅ Твой заказ №{order_id} одобрен администрацией JAKONI."
        elif action == "reject":
            await con.execute(
                "UPDATE orders SET status='rejected', updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (order_id,)
            )
            await con.execute(
                "UPDATE users SET balance_cents=balance_cents+? WHERE user_id=?", (price, uid)
            )
            await con.execute("""
            INSERT INTO ledger(user_id, amount_cents, reason, unique_key)
            VALUES (?, ?, ?, ?)
            """, (uid, price, f"Возврат за отклонённый заказ №{order_id}", f"order:{order_id}:refund"))
            result_text = "❌ Заказ отклонён, средства возвращены."
            user_text = (
                f"❌ Заказ №{order_id} отклонён.\n"
                f"💰 {money(price)} возвращены на твой баланс."
            )
        else:
            await con.rollback()
            await call.answer("Неизвестное действие.", show_alert=True)
            return
        await con.commit()

    try:
        await call.bot.send_message(uid, user_text)
    except Exception:
        logging.exception("Could not notify user %s", uid)
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await call.answer(result_text, show_alert=True)


@dp.message(Command("addproduct"))
async def add_product(message: Message):
    if not is_admin(message.from_user.id):
        return
    raw = message.text.partition(" ")[2]
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 4 or parts[0].lower() not in ("cs2", "gifts"):
        await message.answer(
            "Формат:\n<code>/addproduct cs2 | Название | Цена | Описание</code>\n"
            "<code>/addproduct gifts | Название | Цена | Описание</code>",
            parse_mode="HTML"
        )
        return
    category, name, price_raw, description = parts[:4]
    try:
        price_decimal = Decimal(price_raw.replace(",", "."))
        price_cents = int(price_decimal * 100)
        if price_decimal <= 0 or price_cents < MIN_ORDER_CENTS:
            raise ValueError
    except (InvalidOperation, ValueError):
        await message.answer("Цена должна быть числом не меньше 444,44 ⭐.")
        return
    async with db() as con:
        cur = await con.execute("""
        INSERT INTO products(category, name, price_cents, description)
        VALUES (?, ?, ?, ?)
        """, (category.lower(), name, price_cents, description))
        product_id = cur.lastrowid
        await con.commit()
    await message.answer(
        f"✅ Товар добавлен. ID: <code>{product_id}</code>\n"
        f"Чтобы добавить фото: <code>/setphoto {product_id}</code>",
        parse_mode="HTML"
    )


BANNER_TARGET = {}

@dp.message(Command("setbanner"))
async def set_section_banner(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=1)
    allowed = {"home", "balance", "referrals", "tasks", "shop", "profile", "top"}
    if len(parts) != 2 or parts[1].strip().lower() not in allowed:
        await message.answer(
            "Используй: /setbanner home|balance|referrals|tasks|shop|profile|top"
        )
        return
    key = parts[1].strip().lower()
    BANNER_TARGET[message.from_user.id] = key
    await message.answer(f"🖼 Отправь изображение для раздела <b>{key}</b>.", parse_mode="HTML")


@dp.message(F.photo)
async def receive_uploaded_photo(message: Message):
    uid = message.from_user.id
    if not is_admin(uid):
        return
    file_id = message.photo[-1].file_id
    if uid in BANNER_TARGET:
        key = BANNER_TARGET.pop(uid)
        async with db() as con:
            await con.execute(
                "INSERT OR REPLACE INTO section_banners(section_key, photo_file_id, updated_at) "
                "VALUES (?, ?, CURRENT_TIMESTAMP)", (key, file_id)
            )
            await con.commit()
        await message.answer(f"✅ Баннер для раздела <b>{key}</b> сохранён.", parse_mode="HTML")
        return
    if uid in PHOTO_TARGET:
        product_id = PHOTO_TARGET.pop(uid)
        async with db() as con:
            await con.execute("UPDATE products SET photo_file_id=? WHERE id=?", (file_id, product_id))
            await con.commit()
        await message.answer(f"✅ Фото сохранено для товара #{product_id}.")


@dp.message(Command("setphoto"))
async def set_product_photo(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Используй: /setphoto ID_товара")
        return
    product_id = int(parts[1])
    async with db() as con:
        cur = await con.execute("SELECT id FROM products WHERE id=?", (product_id,))
        if not await cur.fetchone():
            await message.answer("Товар с таким ID не найден.")
            return
    WAITING_PRODUCT_PHOTO.add(message.from_user.id)
    # ID запоминаем отдельно для простого сценария ожидания фото.
    WAITING_PRODUCT_PHOTO.discard(message.from_user.id)
    PHOTO_TARGET[message.from_user.id] = product_id
    await message.answer(f"📸 Теперь отправь фото для товара #{product_id}.")


PHOTO_TARGET = {}


@dp.message(Command("delproduct"))
async def delete_product(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Используй: /delproduct ID")
        return
    async with db() as con:
        await con.execute("UPDATE products SET is_active=0 WHERE id=?", (int(parts[1]),))
        await con.commit()
    await message.answer("🗑 Товар скрыт из каталога. История заказов сохранена.")


@dp.message(Command("block"))
async def block_user(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=2)
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Используй: /block USER_ID причина")
        return
    target = int(parts[1])
    if target in ADMIN_IDS:
        await message.answer("Нельзя заблокировать администратора.")
        return
    reason = parts[2] if len(parts) > 2 else "Нарушение правил"
    async with db() as con:
        await con.execute("BEGIN IMMEDIATE")
        cur = await con.execute("SELECT user_id FROM users WHERE user_id=?", (target,))
        if not await cur.fetchone():
            await con.rollback()
            await message.answer("Пользователь не найден.")
            return
        await con.execute(
            "INSERT OR REPLACE INTO user_blocks(user_id, reason) VALUES (?, ?)", (target, reason)
        )
        await con.execute("UPDATE users SET is_active=0 WHERE user_id=?", (target,))
        # Отзываем все прямые/многоуровневые реферальные выплаты,
        # ранее выданные за этого пользователя. Уникальный ключ исключает повторный отзыв.
        cur = await con.execute("""
        SELECT user_id, amount_cents, unique_key FROM ledger
        WHERE unique_key LIKE ? AND amount_cents > 0
        """, (f"ref:{target}:level:%",))
        rewards = await cur.fetchall()
        revoked_total = 0
        for recipient_id, amount, original_key in rewards:
            revoke_key = f"revoke:{original_key}"
            cur = await con.execute("SELECT 1 FROM ledger WHERE unique_key=?", (revoke_key,))
            if await cur.fetchone():
                continue
            await con.execute("""
            INSERT INTO ledger(user_id, amount_cents, reason, unique_key)
            VALUES (?, ?, ?, ?)
            """, (
                recipient_id, -amount, f"Отмена реферальной награды за пользователя {target}", revoke_key
            ))
            await con.execute(
                "UPDATE users SET balance_cents=balance_cents-? WHERE user_id=?",
                (amount, recipient_id)
            )
            revoked_total += amount
        await con.commit()
    await message.answer(
        f"🚫 Пользователь <code>{target}</code> заблокирован.\n"
        f"💸 Отозвано реферальных начислений: {money(revoked_total)}",
        parse_mode="HTML"
    )
    try:
        await message.bot.send_message(target, "⛔ Ваш аккаунт JAKONI заблокирован администрацией.")
    except Exception:
        pass


@dp.message(Command("unblock"))
async def unblock_user(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Используй: /unblock USER_ID")
        return
    async with db() as con:
        await con.execute("DELETE FROM user_blocks WHERE user_id=?", (int(parts[1]),))
        await con.commit()
    await message.answer("✅ Блокировка снята. Для восстановления доступа пользователь должен пройти проверку подписки.")


@dp.message(Command("withdrawstars"))
async def request_stars_withdrawal(message: Message):
    if not await check_access(message):
        return
    parts = (message.text or "").split()
    if len(parts) != 2:
        await message.answer("Формат: /withdrawstars 150\nМинимальная заявка — 150 JAKONI Stars. Администратор свяжется с тобой для уточнения способа выплаты.")
        return
    try:
        amount = Decimal(parts[1].replace(",", "."))
        amount_cents = int(amount * 100)
        if amount <= 0 or amount * 100 != amount_cents:
            raise ValueError
    except (InvalidOperation, ValueError):
        await message.answer("Укажи корректную сумму в JAKONI Stars, например: /withdrawstars 150")
        return
    if amount_cents < 15000:
        await message.answer("Минимальная сумма заявки — 150 JAKONI Stars.")
        return
    uid = message.from_user.id
    async with db() as con:
        await con.execute("BEGIN IMMEDIATE")
        cur = await con.execute("SELECT balance_cents FROM users WHERE user_id=? AND is_active=1", (uid,))
        row = await cur.fetchone()
        if not row or row[0] < amount_cents:
            await con.rollback()
            await message.answer("Недостаточно доступных JAKONI Stars на балансе.")
            return
        await con.execute("UPDATE users SET balance_cents=balance_cents-? WHERE user_id=?", (amount_cents, uid))
        cur = await con.execute("INSERT INTO payout_requests(user_id,amount_cents) VALUES(?,?)", (uid, amount_cents))
        request_id = cur.lastrowid
        await con.execute("INSERT INTO ledger(user_id,amount_cents,reason,unique_key) VALUES(?,?,?,?)", (uid, -amount_cents, f"Заявка на вывод №{request_id}", f"payout:{request_id}:debit"))
        await con.commit()
    await message.answer(f"✅ Заявка №{request_id} создана на {money(amount_cents)}. Средства временно зарезервированы до решения администрации.")
    for admin_id in ADMIN_IDS:
        try:
            await message.bot.send_message(admin_id, f"💸 <b>ЗАЯВКА НА ВЫВОД №{request_id}</b>\nПользователь: <code>{uid}</code>\nСумма: <b>{money(amount_cents)}</b>\n\n/approvepayout {request_id} — подтвердить\n/rejectpayout {request_id} — вернуть средства", parse_mode="HTML")
        except Exception:
            pass


@dp.message(Command("payouts"))
async def admin_payouts(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db() as con:
        cur = await con.execute("SELECT id,user_id,amount_cents,created_at FROM payout_requests WHERE status='pending' ORDER BY id DESC LIMIT 30")
        rows = await cur.fetchall()
    if not rows:
        await message.answer("Ожидающих заявок на вывод нет.")
        return
    lines = ["💸 <b>ЗАЯВКИ НА ВЫВОД</b>"]
    for rid, uid, amount, created in rows:
        lines.append(f"\n№{rid} · <code>{uid}</code> · <b>{money(amount)}</b> · {created}\n/approvepayout {rid} | /rejectpayout {rid}")
    await message.answer("".join(lines), parse_mode="HTML")


@dp.message(Command("approvepayout"))
async def approve_payout(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Формат: /approvepayout ID")
        return
    async with db() as con:
        cur = await con.execute("UPDATE payout_requests SET status='approved',processed_at=CURRENT_TIMESTAMP WHERE id=? AND status='pending'", (int(parts[1]),))
        await con.commit()
    await message.answer("✅ Заявка отмечена как подтверждённая." if cur.rowcount else "Заявка не найдена или уже обработана.")


@dp.message(Command("rejectpayout"))
async def reject_payout(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Формат: /rejectpayout ID")
        return
    rid = int(parts[1])
    async with db() as con:
        await con.execute("BEGIN IMMEDIATE")
        cur = await con.execute("SELECT user_id,amount_cents FROM payout_requests WHERE id=? AND status='pending'", (rid,))
        row = await cur.fetchone()
        if not row:
            await con.rollback()
            await message.answer("Заявка не найдена или уже обработана.")
            return
        uid, amount = row
        await con.execute("UPDATE payout_requests SET status='rejected',processed_at=CURRENT_TIMESTAMP WHERE id=?", (rid,))
        await con.execute("UPDATE users SET balance_cents=balance_cents+? WHERE user_id=?", (amount, uid))
        await con.execute("INSERT INTO ledger(user_id,amount_cents,reason,unique_key) VALUES(?,?,?,?)", (uid, amount, f"Возврат по заявке на вывод №{rid}", f"payout:{rid}:refund"))
        await con.commit()
    await message.answer(f"↩️ Заявка №{rid} отклонена, {money(amount)} возвращены пользователю.")
    try:
        await message.bot.send_message(uid, f"Заявка на вывод №{rid} отклонена. {money(amount)} возвращены на баланс.")
    except Exception:
        pass


@dp.message(Command("stats"))
async def stats(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db() as con:
        cur = await con.execute("SELECT COUNT(*), SUM(is_active) FROM users")
        total, active = await cur.fetchone()
        cur = await con.execute("SELECT COUNT(*) FROM orders")
        orders = (await cur.fetchone())[0]
        cur = await con.execute("SELECT COUNT(*) FROM orders WHERE status='pending'")
        pending = (await cur.fetchone())[0]
        cur = await con.execute("SELECT COUNT(*) FROM products WHERE is_active=1")
        products = (await cur.fetchone())[0]
    await message.answer(
        "📊 <b>СТАТИСТИКА JAKONI</b>\n\n"
        f"👥 Пользователей: {total or 0}\n✅ Активных: {active or 0}\n"
        f"🛍 Товаров: {products}\n📦 Заказов: {orders}\n⏳ Ожидают: {pending}",
        parse_mode="HTML"
    )


@dp.message(F.text == "🔙 Назад")
async def back_to_menu(message: Message):
    if await check_access(message):
        await main_menu(message)


def build_broadcast_keyboard(buttons):
    """Build Telegram inline keyboard from validated broadcast button records."""
    if not buttons:
        return None
    rows = []
    row = []
    for item in buttons[:20]:
        text = str(item.get("text", ""))[:64]
        url = str(item.get("url", ""))
        style = item.get("style")
        if not text or not url:
            continue
        kwargs = {"text": text, "url": url}
        if style in ("primary", "success", "danger"):
            # Button colors are supported by Telegram Bot API 9.4+.
            # Older aiogram releases may not know the style field; retain the
            # button as a normal URL button in that case.
            try:
                button = InlineKeyboardButton(**kwargs, style=style)
            except (TypeError, ValueError):
                button = InlineKeyboardButton(**kwargs)
        else:
            button = InlineKeyboardButton(**kwargs)
        row.append(button)
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def get_broadcast_buttons(campaign_id):
    async with db() as con:
        cur = await con.execute("SELECT buttons_json FROM app_broadcasts WHERE id=?", (campaign_id,))
        row = await cur.fetchone()
    if not row:
        return []
    try:
        value = json.loads(row[0] or "[]")
        return value if isinstance(value, list) else []
    except (TypeError, ValueError):
        return []


async def broadcast_button_prompt(message: Message, campaign_id: int):
    buttons = await get_broadcast_buttons(campaign_id)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Добавить кнопку", callback_data=f"adm:broadcast_button_add:{campaign_id}")],
        [InlineKeyboardButton(text="✅ Готово, к проверке", callback_data=f"adm:broadcast_button_done:{campaign_id}")],
        [InlineKeyboardButton(text="❌ Отменить черновик", callback_data=f"adm:broadcast_cancel:{campaign_id}")]
    ])
    await message.answer(
        f"🔘 Кнопок добавлено: {len(buttons)}. Можно добавить до 20 URL-кнопок. "
        "Они появятся под сообщением рассылки в Telegram, не в Mini App.",
        reply_markup=kb
    )


async def capture_broadcast_button_input(message: Message):
    uid = message.from_user.id
    state = WAITING_BROADCAST_BUTTON.get(uid)
    if not state or not is_admin(uid):
        WAITING_BROADCAST_BUTTON.pop(uid, None)
        return
    value = (message.text or "").strip()
    if value == "/cancel":
        WAITING_BROADCAST_BUTTON.pop(uid, None)
        await message.answer("Добавление кнопки отменено.")
        await broadcast_button_prompt(message, state["campaign_id"])
        return
    if not value or value.startswith("/"):
        await message.answer("Отправь обычный текст или /cancel.")
        return
    if state["step"] == "text":
        if len(value) > 64:
            await message.answer("Текст кнопки должен быть не длиннее 64 символов. Попробуй ещё раз.")
            return
        state["text"] = value
        state["step"] = "url"
        await message.answer("Теперь отправь ссылку кнопки (https://... или tg://...).")
        return
    if state["step"] == "url":
        if not (value.startswith("https://") or value.startswith("http://") or value.startswith("tg://")):
            await message.answer("Нужна корректная ссылка, начинающаяся с https://, http:// или tg://.")
            return
        state["url"] = value
        state["step"] = "style"
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔵 Синяя", callback_data=f"adm:broadcast_button_style:primary:{state['campaign_id']}")],
            [InlineKeyboardButton(text="🟢 Зелёная", callback_data=f"adm:broadcast_button_style:success:{state['campaign_id']}")],
            [InlineKeyboardButton(text="🔴 Красная", callback_data=f"adm:broadcast_button_style:danger:{state['campaign_id']}")],
            [InlineKeyboardButton(text="⚪ Стандартная", callback_data=f"adm:broadcast_button_style:none:{state['campaign_id']}")]
        ])
        await message.answer("Выбери цвет кнопки. Цвета доступны в Telegram Bot API 9.4+; на старых клиентах кнопка может отображаться стандартно.", reply_markup=kb)
        return


async def start_bot_broadcast(bot: Bot, campaign_id: int):
    if campaign_id in BOT_BROADCAST_JOBS and not BOT_BROADCAST_JOBS[campaign_id].done():
        raise ValueError('Эта рассылка уже выполняется')
    async with db() as con:
        await con.execute('BEGIN IMMEDIATE')
        cur = await con.execute('SELECT target,status FROM app_broadcasts WHERE id=?', (campaign_id,))
        campaign = await cur.fetchone()
        if not campaign:
            await con.rollback(); raise ValueError('Черновик рассылки не найден')
        if campaign[1] not in ('draft', 'paused'):
            await con.rollback(); raise ValueError('Эту рассылку нельзя запустить повторно')
        cur = await con.execute('SELECT COUNT(*) FROM app_broadcast_recipients WHERE broadcast_id=?', (campaign_id,))
        existing = int((await cur.fetchone())[0] or 0)
        if not existing:
            if campaign[0] == 'active_7d':
                try:
                    cur = await con.execute('SELECT u.user_id FROM users u JOIN app_presence p ON p.user_id=u.user_id WHERE u.is_active=1 AND p.last_seen>=?', (time.time()-7*86400,))
                except Exception:
                    cur = await con.execute('SELECT user_id FROM users WHERE is_active=1')
            else:
                cur = await con.execute('SELECT user_id FROM users')
            ids = [int(r[0]) for r in await cur.fetchall()]
            await con.executemany('INSERT OR IGNORE INTO app_broadcast_recipients(broadcast_id,user_id) VALUES(?,?)', [(campaign_id, uid) for uid in ids])
        cur = await con.execute("SELECT COUNT(*) FROM app_broadcast_recipients WHERE broadcast_id=? AND status='pending'", (campaign_id,))
        pending = int((await cur.fetchone())[0] or 0)
        cur = await con.execute('SELECT COUNT(*) FROM app_broadcast_recipients WHERE broadcast_id=?', (campaign_id,))
        total = int((await cur.fetchone())[0] or 0)
        if total == 0:
            await con.rollback(); raise ValueError('В выбранной аудитории нет активных пользователей')
        await con.execute("UPDATE app_broadcasts SET status='sending',total=?,started_at=COALESCE(started_at,CURRENT_TIMESTAMP) WHERE id=?", (total,campaign_id))
        await con.commit()
    BOT_BROADCAST_JOBS[campaign_id] = asyncio.create_task(_bot_broadcast_worker(bot, campaign_id))
    return total


async def _bot_broadcast_worker(bot: Bot, campaign_id: int):
    try:
        async with db() as con:
            con.row_factory = aiosqlite.Row
            cur = await con.execute('SELECT source_chat_id,source_message_id,buttons_json FROM app_broadcasts WHERE id=?', (campaign_id,))
            source = await cur.fetchone()
        if not source or not source['source_chat_id'] or not source['source_message_id']:
            raise RuntimeError('Не найдено исходное сообщение рассылки')
        try:
            broadcast_buttons = json.loads(source['buttons_json'] or '[]')
        except (TypeError, ValueError):
            broadcast_buttons = []
        broadcast_markup = build_broadcast_keyboard(broadcast_buttons)
        semaphore = asyncio.Semaphore(8)
        pace_lock = asyncio.Lock()
        next_send = 0.0
        async def send_one(rec):
            nonlocal next_send
            async with semaphore:
                status, error = 'failed', ''
                for attempt in range(4):
                    async with pace_lock:
                        delay = next_send - asyncio.get_running_loop().time()
                        if delay > 0: await asyncio.sleep(delay)
                        next_send = asyncio.get_running_loop().time() + 0.05
                    try:
                        await bot.copy_message(chat_id=int(rec['user_id']), from_chat_id=int(source['source_chat_id']), message_id=int(source['source_message_id']), reply_markup=broadcast_markup)
                        status, error = 'sent', ''
                        break
                    except Exception as exc:
                        retry_after = getattr(exc, 'retry_after', None)
                        if retry_after is not None and attempt < 3:
                            try: wait = float(retry_after)
                            except Exception: wait = 2.0
                            await asyncio.sleep(max(1.0, min(wait, 30.0)))
                            continue
                        error = str(exc)[:300]
                        break
                async with db() as con:
                    await con.execute("UPDATE app_broadcast_recipients SET status=?,error=?,sent_at=CURRENT_TIMESTAMP WHERE id=? AND status='pending'", (status,error,rec['id']))
                    await con.execute('UPDATE app_broadcasts SET sent=sent+?,failed=failed+? WHERE id=?', (1 if status=='sent' else 0,1 if status=='failed' else 0,campaign_id))
                    await con.commit()
        last_id = 0
        while True:
            async with db() as con:
                con.row_factory = aiosqlite.Row
                cur = await con.execute("SELECT id,user_id FROM app_broadcast_recipients WHERE broadcast_id=? AND status='pending' AND id>? ORDER BY id LIMIT 100", (campaign_id,last_id))
                rows = await cur.fetchall()
            if not rows: break
            last_id = int(rows[-1]['id'])
            await asyncio.gather(*(send_one(row) for row in rows))
        async with db() as con:
            await con.execute("UPDATE app_broadcasts SET status='completed',finished_at=CURRENT_TIMESTAMP WHERE id=?", (campaign_id,))
            await con.commit()
    except Exception:
        logging.exception('Bot broadcast %s paused', campaign_id)
        async with db() as con:
            await con.execute("UPDATE app_broadcasts SET status='paused' WHERE id=?", (campaign_id,))
            await con.commit()
    finally:
        BOT_BROADCAST_JOBS.pop(campaign_id, None)


async def capture_broadcast_message(message: Message):
    uid = message.from_user.id
    if not is_admin(uid):
        WAITING_BROADCAST_CONTENT.pop(uid, None); return
    if message.text and message.text.strip() == '/cancel':
        WAITING_BROADCAST_CONTENT.pop(uid, None)
        await message.answer('Создание рассылки отменено.'); return
    if message.text and message.text.startswith('/'):
        await message.answer('Сначала отправь содержимое рассылки или /cancel для отмены.')
        return
    if message.content_type in ('new_chat_members','left_chat_member','pinned_message','contact','location','venue'):
        await message.answer('Этот тип сообщения нельзя использовать. Отправь текст, стикер или вложение.'); return
    target = WAITING_BROADCAST_CONTENT.pop(uid)
    label = 'премиум-стикер' if message.sticker else ('текст' if message.text else 'медиа/сообщение')
    body = message.text or message.caption or f'Рассылка: {label}'
    async with db() as con:
        cur = await con.execute('INSERT INTO app_broadcasts(title,message_text,target,source_chat_id,source_message_id) VALUES(?,?,?,?,?)', (f'Рассылка из Telegram · {datetime.now().strftime("%d.%m %H:%M")}', body[:4096], target, message.chat.id, message.message_id))
        campaign_id = int(cur.lastrowid)
        await con.commit()
        cur = await con.execute('SELECT COUNT(*) FROM users')
        audience = int((await cur.fetchone())[0] or 0)
    await message.answer(
        f'✅ <b>Черновик #{campaign_id} сохранён</b>\nТип: {label}\n'
        f'Аудитория: {"вся база бота" if target=="all" else "активные за 7 дней"}\n'
        f'Ориентировочно получателей: {audience}\n\n'
        'Теперь можно добавить кнопки-ссылки, которые будут отображаться под сообщением в Telegram.',
        parse_mode='HTML'
    )
    await broadcast_button_prompt(message, campaign_id)


@dp.message()
async def fallback(message: Message):
    if await check_access(message):
        await main_menu(message)


async def main():
    if not TOKEN or "PASTE_TOKEN" in TOKEN:
        raise RuntimeError("Заполните BOT_TOKEN в переменных Railway")
    if len(CHANNELS) != 3:
        raise RuntimeError("Нужно указать ровно 3 канала и ссылки на них в Railway")
    await init_db()
    import uvicorn
    from webapp import (
        app as mini_app,
        process_star_pre_checkout,
        process_star_successful_payment,
    )

    # Telegram Stars updates are handled through the same Polling connection.
    # This avoids a conflict between getUpdates and an already configured webhook.
    @dp.pre_checkout_query()
    async def handle_stars_pre_checkout(query: PreCheckoutQuery):
        await process_star_pre_checkout(query.model_dump(by_alias=True, exclude_none=True))

    @dp.message(F.successful_payment)
    async def handle_stars_successful_payment(message: Message):
        await process_star_successful_payment(message.model_dump(by_alias=True, exclude_none=True))

    @dp.message(F.refunded_payment)
    async def handle_stars_refunded_payment(message: Message):
        refunded = message.refunded_payment
        if not refunded or refunded.currency != "XTR":
            return
        charge_id = str(refunded.telegram_payment_charge_id or "")
        refund_stars = int(refunded.total_amount or 0)
        if not charge_id:
            return
        async with db() as con:
            await con.execute("BEGIN IMMEDIATE")
            cur = await con.execute(
                "SELECT user_id,stars,credit_cents,status FROM star_payments WHERE telegram_charge_id=?",
                (charge_id,)
            )
            row = await cur.fetchone()
            if row and row[3] == "paid" and int(row[1]) == refund_stars:
                uid, stars, credit, _ = row
                await con.execute(
                    "UPDATE users SET balance_cents=balance_cents-? WHERE user_id=?",
                    (credit, uid)
                )
                await con.execute(
                    "UPDATE star_payments SET status='refunded',refunded_at=? WHERE telegram_charge_id=?",
                    (time.time(), charge_id)
                )
                await con.execute(
                    "INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)",
                    (uid, -credit, f"ВОЗВРАТ TELEGRAM STARS · {stars} ⭐")
                )
                await con.execute(
                    "INSERT INTO economy_events(user_id,event_type,amount_cents,details_json,created_at) VALUES(?,?,?,?,?)",
                    (uid, "telegram_stars_refund", -credit,
                     json.dumps({"stars": stars, "charge_id": charge_id}, ensure_ascii=False), time.time())
                )
            await con.commit()

    async with Bot(TOKEN) as bot:
        # Polling and webhook cannot run simultaneously for the same Telegram bot.
        # Remove the old webhook but preserve pending updates; Stars payments are
        # now processed by the Polling handlers above.
        await bot.delete_webhook(drop_pending_updates=False)

        server = uvicorn.Server(uvicorn.Config(
            mini_app, host="0.0.0.0", port=int(os.getenv("PORT", "8080")),
            log_level="warning", access_log=False
        ))
        await asyncio.gather(dp.start_polling(bot), server.serve())


if __name__ == "__main__":
    asyncio.run(main())
