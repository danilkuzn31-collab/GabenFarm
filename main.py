import os
import re
import json
import math
import secrets
import sqlite3
import urllib.parse
import urllib.request
import urllib.error
import time
import hmac
import hashlib
import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "webapp"
DB_PATH = Path(os.getenv("DB_PATH", str(BASE_DIR / "puhly_gaben.sqlite3")))
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip()
TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
STARS_TO_G = max(1, int(os.getenv("STARS_TO_G", "15")))
INIT_DATA_MAX_AGE = 86400

app = FastAPI(title="Пухлый Габен Mini App")
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

CASES = {
    "warmup": {"name": "CS:GO Weapon Case", "price": 15},
    "weapon": {"name": "eSports 2013 Case", "price": 60},
    "premium": {"name": "Operation Bravo Case", "price": 100},
    "secret": {"name": "CS:GO Weapon Case 2", "price": 250},
    "dragon": {"name": "eSports 2013 Winter Case", "price": 500},
    "legend": {"name": "Winter Offensive Weapon Case", "price": 1000},
}
PRIZES = [
    {"name": "MP9 | Sand Dashed", "rarity": "Consumer Grade", "value": 4, "weight": 42, "emoji": "🔫"},
    {"name": "Glock-18 | High Beam", "rarity": "Mil-Spec", "value": 8, "weight": 28, "emoji": "🔫"},
    {"name": "P90 | Freight", "rarity": "Mil-Spec", "value": 15, "weight": 17, "emoji": "🔫"},
    {"name": "AK-47 | Slate", "rarity": "Restricted", "value": 35, "weight": 9, "emoji": "🎯"},
    {"name": "AWP | Atheris", "rarity": "Classified", "value": 90, "weight": 3, "emoji": "🎯"},
    {"name": "★ Rare Special Item", "rarity": "Covert", "value": 250, "weight": 1, "emoji": "💎"},
]
# Curated demo target catalog. Values are illustrative G units, not market prices.
UPGRADE_CATALOG = [
    {"id":"glock-water","name":"Glock-18 | Water Elemental","rarity":"Classified","value":70,"emoji":"🔫"},
    {"id":"m4a1-decimator","name":"M4A1-S | Decimator","rarity":"Classified","value":95,"emoji":"🎯"},
    {"id":"awp-atheris","name":"AWP | Atheris","rarity":"Classified","value":120,"emoji":"🎯"},
    {"id":"ak-neon","name":"AK-47 | Neon Revolution","rarity":"Covert","value":180,"emoji":"🔥"},
    {"id":"usp-kill","name":"USP-S | Kill Confirmed","rarity":"Covert","value":260,"emoji":"🔫"},
    {"id":"awp-asiimov","name":"AWP | Asiimov","rarity":"Covert","value":350,"emoji":"🎯"},
    {"id":"knife-tiger","name":"★ Bowie Knife | Tiger Tooth","rarity":"Rare Special","value":600,"emoji":"🗡️"},
    {"id":"gloves-crimson","name":"★ Specialist Gloves | Crimson Web","rarity":"Rare Special","value":900,"emoji":"🧤"},
    {"id":"ak-fire","name":"AK-47 | Fire Serpent","rarity":"Covert","value":1400,"emoji":"🔥"},
    {"id":"awp-dragon","name":"AWP | Dragon Lore","rarity":"Covert","value":2500,"emoji":"🐉"},
    {"id":"knife-karambit","name":"★ Karambit | Doppler","rarity":"Rare Special","value":4000,"emoji":"🗡️"},
    {"id":"gloves-pandora","name":"★ Sport Gloves | Pandora's Box","rarity":"Rare Special","value":7000,"emoji":"🧤"},
]

# Live CS2 item catalogue (official in-game item names/images via ByMykel dataset).
# G values below are illustrative game values, not Steam Market quotes.
_CS2_SKINS_CACHE = {"at": 0, "items": []}
_CS2_CACHE_TTL = 6 * 60 * 60
_CS2_RARITY_VALUES = {
    "Consumer Grade": 8, "Industrial Grade": 12, "Mil-Spec Grade": 24,
    "Restricted": 55, "Classified": 130, "Covert": 320,
    "Contraband": 900, "Extraordinary": 650,
}

def get_cs2_skins(force=False):
    now = time.time()
    if _CS2_SKINS_CACHE["items"] and not force and now - _CS2_SKINS_CACHE["at"] < _CS2_CACHE_TTL:
        return _CS2_SKINS_CACHE["items"]
    url = "https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/skins.json"
    req = urllib.request.Request(url, headers={"User-Agent": "PuhlyGabenMiniApp/1.2"})
    with urllib.request.urlopen(req, timeout=18) as response:
        raw = json.loads(response.read().decode("utf-8"))
    items = []
    for row in raw if isinstance(raw, list) else []:
        image = row.get("image")
        name = row.get("name")
        if not image or not name:
            continue
        rarity_obj = row.get("rarity") or {}
        rarity = str(rarity_obj.get("name") or "Mil-Spec Grade")
        value = _CS2_RARITY_VALUES.get(rarity, 24)
        items.append({"id": str(row.get("id") or name), "name": str(name),
                      "rarity": rarity, "value": value, "image": image,
                      "rarity_color": str(rarity_obj.get("color") or "#4b69ff")})
    if not items:
        raise RuntimeError("CS2 catalogue returned no usable skins")
    _CS2_SKINS_CACHE.update({"at": now, "items": items})
    return items

_CS2_CRATES_CACHE = {"at": 0, "items": []}
def get_cs2_crates():
    now = time.time()
    if _CS2_CRATES_CACHE["items"] and now - _CS2_CRATES_CACHE["at"] < _CS2_CACHE_TTL:
        return _CS2_CRATES_CACHE["items"]
    url = "https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/crates.json"
    req = urllib.request.Request(url, headers={"User-Agent": "PuhlyGabenMiniApp/1.2"})
    with urllib.request.urlopen(req, timeout=18) as response:
        raw = json.loads(response.read().decode("utf-8"))
    items = [{"id": str(x.get("id", "")), "name": str(x.get("name", "")), "image": str(x.get("image", ""))}
             for x in raw if x.get("name") and x.get("image") and "case" in str(x.get("name", "")).lower()]
    _CS2_CRATES_CACHE.update({"at": now, "items": items})
    return items

def choose_cs2_prize(case_price=50):
    """Select a CS2 item with a rarity prior tilted to a theoretical 70% case RTP.

    Item values are demo G tiers (not market prices). The weighting is calculated
    server-side per case price, so the expected sum of demo item values approaches
    70% of the case cost over a sufficiently large number of openings.
    """
    try:
        items = get_cs2_skins()
        pool = [x for x in items if x["rarity"] in ("Consumer Grade", "Industrial Grade", "Mil-Spec Grade", "Restricted", "Classified", "Covert", "Extraordinary", "Contraband")]
        if not pool:
            pool = items
        rarity_prior = {"Consumer Grade": 34, "Industrial Grade": 27, "Mil-Spec Grade": 22,
                        "Restricted": 11, "Classified": 4, "Covert": 1.5,
                        "Extraordinary": .35, "Contraband": .05}
        values = [float(x["value"]) for x in pool]
        base = [rarity_prior.get(x["rarity"], 1.0) for x in pool]
        low, high = min(values), max(values)
        target = max(low, min(high, float(case_price) * 0.70))
        span = max(1.0, high - low)
        def weighted_mean(k):
            ws = [b * math.exp(max(-60.0, min(60.0, -k * (v-low) / span))) for b,v in zip(base,values)]
            total = sum(ws) or 1.0
            return sum(v*w for v,w in zip(values,ws)) / total
        left, right = -60.0, 60.0
        for _ in range(48):
            mid = (left + right) / 2
            if weighted_mean(mid) > target:
                left = mid
            else:
                right = mid
        k = (left + right) / 2
        weights = [b * math.exp(max(-60.0, min(60.0, -k * (v-low) / span))) for b,v in zip(base,values)]
        chosen = secrets.SystemRandom().choices(pool, weights=weights, k=1)[0]
        return {"id": chosen["id"], "name": chosen["name"], "rarity": chosen["rarity"],
                "value": chosen["value"], "image": chosen["image"], "emoji": ""}
    except Exception as exc:
        raise RuntimeError("CS2 skin source unavailable") from exc

# Steam Store search is public. Prices are displayed as Steam reference prices only;
# this prototype does not sell keys or process purchases.
STEAM_COUNTRY = os.getenv("STEAM_COUNTRY", "de").strip().lower() or "de"
STEAM_LANGUAGE = os.getenv("STEAM_LANGUAGE", "russian").strip() or "russian"
_STEAM_CACHE = {}
_STEAM_CACHE_TTL = 300

def _steam_request_json(url: str):
    request = urllib.request.Request(url, headers={"User-Agent": "PuhlyGabenMiniApp/1.0"})
    with urllib.request.urlopen(request, timeout=8) as response:
        return json.loads(response.read().decode("utf-8"))

def _steam_item(item: dict):
    app_id = int(item.get("id", 0) or 0)
    if not app_id:
        return None
    price = item.get("price") or {}
    if item.get("is_free"):
        final_price = 0
        currency = "EUR"
        price_text = "Бесплатно"
    else:
        final_price = price.get("final", item.get("final_price"))
        currency = price.get("currency", item.get("currency"))
        price_text = price.get("final_formatted") or item.get("final_formatted")
    if not price_text and final_price is not None:
        symbols = {"EUR": "€", "USD": "$", "GBP": "£", "RUB": "₽"}
        price_text = f"{int(final_price) / 100:.2f} {symbols.get(currency, currency or '')}".strip()
    return {
        "app_id": app_id,
        "name": str(item.get("name", "Steam game")),
        "image": item.get("tiny_image") or item.get("small_capsule_image") or f"https://cdn.akamai.steamstatic.com/steam/apps/{app_id}/header.jpg",
        "header_image": item.get("header_image") or item.get("large_capsule_image") or f"https://cdn.akamai.steamstatic.com/steam/apps/{app_id}/header.jpg",
        "price_text": price_text or "Цена не указана",
        "price_cents": final_price,
        "currency": currency,
        "steam_url": f"https://store.steampowered.com/app/{app_id}/",
    }

def _steam_app_details_sync(app_id: int):
    params = urllib.parse.urlencode({"appids": app_id, "cc": STEAM_COUNTRY, "l": STEAM_LANGUAGE})
    payload = _steam_request_json("https://store.steampowered.com/api/appdetails?" + params)
    entry = payload.get(str(app_id), {}) or {}
    if not entry.get("success") or not isinstance(entry.get("data"), dict):
        raise HTTPException(status_code=404, detail="Игра не найдена в Steam")
    data = entry["data"]
    price = data.get("price_overview") or {}
    if data.get("is_free"):
        price_cents = 0
        currency = "EUR"
        price_text = "Бесплатно"
    elif price:
        price_cents = int(price.get("final", 0))
        currency = str(price.get("currency", "EUR"))
        price_text = str(price.get("final_formatted", "Цена не указана"))
    else:
        raise HTTPException(status_code=400, detail="У этой игры сейчас нет доступной цены в Steam")
    # Demo conversion only: 1 EUR = 100 G. It is not a real exchange rate or payment price.
    if currency != "EUR":
        raise HTTPException(status_code=400, detail="Покупка в демо-магазине доступна только для цен Steam в EUR")
    price_g = int((price_cents + 99) // 100)
    return {
        "app_id": app_id,
        "name": str(data.get("name", "Steam game")),
        "price_cents": price_cents,
        "currency": currency,
        "price_text": price_text,
        "price_g": price_g,
        "steam_url": f"https://store.steampowered.com/app/{app_id}/",
    }

async def steam_app_details(app_id: int):
    import asyncio
    try:
        return await asyncio.to_thread(_steam_app_details_sync, app_id)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Не удалось проверить актуальную цену игры в Steam") from exc

def _steam_search_sync(term: str):
    common = {"l": STEAM_LANGUAGE, "cc": STEAM_COUNTRY}
    featured_map = {"popular": "top_sellers", "top sellers": "top_sellers", "new releases": "new_releases"}
    if term.lower() in featured_map:
        params = urllib.parse.urlencode(common)
        payload = _steam_request_json("https://store.steampowered.com/api/featuredcategories/?" + params)
        category = payload.get(featured_map[term.lower()], {}) or {}
        raw_items = category.get("items", [])
    else:
        params = urllib.parse.urlencode({"term": term, **common})
        payload = _steam_request_json("https://store.steampowered.com/api/storesearch/?" + params)
        raw_items = payload.get("items", [])
    items = []
    for raw in raw_items[:30]:
        normalized = _steam_item(raw)
        if normalized:
            items.append(normalized)
    return items

async def steam_search(term: str):
    term = (term or "popular").strip()[:80] or "popular"
    cache_key = (term.lower(), STEAM_COUNTRY, STEAM_LANGUAGE)
    cached = _STEAM_CACHE.get(cache_key)
    now = time.time()
    if cached and now - cached[0] < _STEAM_CACHE_TTL:
        return cached[1]
    import asyncio
    try:
        result = await asyncio.to_thread(_steam_search_sync, term)
    except Exception as exc:
        # Do not expose upstream internals to the Mini App.
        raise HTTPException(status_code=502, detail="Каталог Steam временно недоступен. Попробуй ещё раз.") from exc
    _STEAM_CACHE[cache_key] = (now, result)
    return result

def connect():
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con

def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS demo_users (
            client_id TEXT PRIMARY KEY, balance INTEGER NOT NULL DEFAULT 0)""")
        con.execute("""CREATE TABLE IF NOT EXISTS demo_inventory (
            id INTEGER PRIMARY KEY AUTOINCREMENT, client_id TEXT NOT NULL,
            item_name TEXT NOT NULL, rarity TEXT NOT NULL, value INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        inventory_columns = {row[1] for row in con.execute("PRAGMA table_info(demo_inventory)").fetchall()}
        if "image_url" not in inventory_columns:
            con.execute("ALTER TABLE demo_inventory ADD COLUMN image_url TEXT NOT NULL DEFAULT ''")
        con.execute("""CREATE TABLE IF NOT EXISTS demo_openings (
            id INTEGER PRIMARY KEY AUTOINCREMENT, client_id TEXT NOT NULL,
            case_id TEXT NOT NULL, cost INTEGER NOT NULL, item_name TEXT NOT NULL,
            item_value INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        con.execute("""CREATE TABLE IF NOT EXISTS demo_mines (
            id INTEGER PRIMARY KEY AUTOINCREMENT, client_id TEXT NOT NULL,
            bet INTEGER NOT NULL, mine_count INTEGER NOT NULL, mine_cells TEXT NOT NULL,
            opened_cells TEXT NOT NULL DEFAULT '[]', multiplier REAL NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        con.execute("""CREATE TABLE IF NOT EXISTS demo_owned_games (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_id TEXT NOT NULL,
            app_id INTEGER NOT NULL,
            game_name TEXT NOT NULL,
            price_g INTEGER NOT NULL,
            steam_price_text TEXT NOT NULL,
            steam_url TEXT NOT NULL,
            purchased_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(client_id, app_id))""")
        con.execute("""CREATE TABLE IF NOT EXISTS demo_game_purchases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_id TEXT NOT NULL,
            app_id INTEGER NOT NULL,
            game_name TEXT NOT NULL,
            amount_g INTEGER NOT NULL,
            balance_after INTEGER NOT NULL,
            steam_price_text TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_owned_games_client ON demo_owned_games(client_id, id DESC)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_game_purchases_client ON demo_game_purchases(client_id, id DESC)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_demo_inventory_client ON demo_inventory(client_id, id DESC)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_demo_mines_client ON demo_mines(client_id, id DESC)")
        con.execute("""CREATE TABLE IF NOT EXISTS stars_invoices (
            id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL UNIQUE,
            client_id TEXT NOT NULL, telegram_user_id INTEGER NOT NULL,
            stars INTEGER NOT NULL, credit_g INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            telegram_charge_id TEXT UNIQUE,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            paid_at TEXT)""")
        con.execute("""CREATE TABLE IF NOT EXISTS balance_transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, client_id TEXT NOT NULL,
            amount_g INTEGER NOT NULL, kind TEXT NOT NULL, reference TEXT NOT NULL UNIQUE,
            description TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_stars_invoices_user ON stars_invoices(client_id, id DESC)")
        invoice_columns = {row[1] for row in con.execute("PRAGMA table_info(stars_invoices)").fetchall()}
        if "promo_code" not in invoice_columns:
            con.execute("ALTER TABLE stars_invoices ADD COLUMN promo_code TEXT NOT NULL DEFAULT ''")
        con.execute("""CREATE TABLE IF NOT EXISTS admin_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_telegram_id INTEGER NOT NULL,
            target_client_id TEXT NOT NULL,
            amount_g INTEGER NOT NULL,
            reason TEXT NOT NULL,
            reference TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_balance_transactions_user ON balance_transactions(client_id, id DESC)")
        # Durable wallet audit ledger. The existing balance column remains the
        # compatibility balance used by gameplay; triggers ensure every change,
        # including legacy gameplay/admin paths, is recorded atomically.
        con.execute("""CREATE TABLE IF NOT EXISTS wallet_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_id TEXT NOT NULL,
            delta_g INTEGER NOT NULL,
            balance_after INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            reference TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_wallet_ledger_user ON wallet_ledger(client_id,id DESC)")
        con.execute("""INSERT OR IGNORE INTO wallet_ledger(client_id,delta_g,balance_after,event_type,reference)
            SELECT client_id,balance,balance,'opening_balance','opening_' || client_id FROM demo_users""")
        con.execute("""CREATE TRIGGER IF NOT EXISTS trg_wallet_balance_insert
            AFTER INSERT ON demo_users WHEN NEW.balance <> 0 BEGIN
            INSERT OR IGNORE INTO wallet_ledger(client_id,delta_g,balance_after,event_type,reference)
            VALUES(NEW.client_id,NEW.balance,NEW.balance,'opening_balance','opening_' || NEW.client_id);
        END""")
        con.execute("""CREATE TRIGGER IF NOT EXISTS trg_wallet_balance_update
            AFTER UPDATE OF balance ON demo_users WHEN NEW.balance <> OLD.balance BEGIN
            INSERT INTO wallet_ledger(client_id,delta_g,balance_after,event_type,reference)
            VALUES(NEW.client_id,NEW.balance-OLD.balance,NEW.balance,'balance_change',
                   'ledger_' || lower(hex(randomblob(16))));
        END""")
        con.execute("""CREATE TRIGGER IF NOT EXISTS trg_wallet_ledger_no_update
            BEFORE UPDATE ON wallet_ledger BEGIN SELECT RAISE(ABORT,'wallet ledger is append-only'); END""")
        con.execute("""CREATE TRIGGER IF NOT EXISTS trg_wallet_ledger_no_delete
            BEFORE DELETE ON wallet_ledger BEGIN SELECT RAISE(ABORT,'wallet ledger is append-only'); END""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_admin_audit_created ON admin_audit(id DESC)")
        con.execute("""CREATE TABLE IF NOT EXISTS referrals (
            id INTEGER PRIMARY KEY AUTOINCREMENT, referrer_id TEXT NOT NULL,
            referred_id TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_referrals_referrer ON referrals(referrer_id)")
        con.execute("""CREATE TABLE IF NOT EXISTS daily_claims (
            client_id TEXT PRIMARY KEY, streak INTEGER NOT NULL DEFAULT 0,
            last_claim_date TEXT NOT NULL, total_claims INTEGER NOT NULL DEFAULT 1)""")
        daily_cols = {row[1] for row in con.execute("PRAGMA table_info(daily_claims)").fetchall()}
        if 'last_claim_at' not in daily_cols:
            con.execute("ALTER TABLE daily_claims ADD COLUMN last_claim_at TEXT NOT NULL DEFAULT ''")
        con.execute("""CREATE TABLE IF NOT EXISTS task_claims (
            id INTEGER PRIMARY KEY AUTOINCREMENT, client_id TEXT NOT NULL,
            task_id TEXT NOT NULL, reward_g INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(client_id, task_id))""")
        con.execute("""CREATE TABLE IF NOT EXISTS giveaways (
            id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, prize TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '', ends_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        giveaway_cols = {row[1] for row in con.execute("PRAGMA table_info(giveaways)").fetchall()}
        if 'prize_image' not in giveaway_cols:
            con.execute("ALTER TABLE giveaways ADD COLUMN prize_image TEXT NOT NULL DEFAULT ''")
        con.execute("""CREATE TABLE IF NOT EXISTS giveaway_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT, giveaway_id INTEGER NOT NULL,
            client_id TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(giveaway_id, client_id), FOREIGN KEY(giveaway_id) REFERENCES giveaways(id))""")
        con.execute("""CREATE TABLE IF NOT EXISTS promo_codes (
            code TEXT PRIMARY KEY, percent INTEGER NOT NULL CHECK(percent BETWEEN 1 AND 100),
            max_uses INTEGER NOT NULL DEFAULT 0, uses INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        con.execute("""CREATE TABLE IF NOT EXISTS promo_uses (
            id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL, client_id TEXT NOT NULL,
            invoice_payload TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(code, client_id))""")
        con.execute("""CREATE TABLE IF NOT EXISTS giveaway_results (
            giveaway_id INTEGER PRIMARY KEY, winner_client_id TEXT NOT NULL,
            drawn_by INTEGER NOT NULL, drawn_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(giveaway_id) REFERENCES giveaways(id))""")
        con.execute("""CREATE TABLE IF NOT EXISTS race_awards (
            id INTEGER PRIMARY KEY AUTOINCREMENT, season_key TEXT NOT NULL,
            client_id TEXT NOT NULL, place INTEGER NOT NULL, reward_g INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(season_key,client_id), UNIQUE(season_key,place))""")
        # Extended admin controls: skin prizes, editable tasks/free case, moderation and risk log.
        con.execute("""CREATE TABLE IF NOT EXISTS race_prizes (
            place INTEGER PRIMARY KEY CHECK(place BETWEEN 1 AND 10),
            item_name TEXT NOT NULL DEFAULT '', image_url TEXT NOT NULL DEFAULT '',
            reward_g INTEGER NOT NULL DEFAULT 0)""")
        con.execute("""CREATE TABLE IF NOT EXISTS admin_tasks (
            task_id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL, goal INTEGER NOT NULL DEFAULT 1, reward_g INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            target_chat TEXT NOT NULL DEFAULT '')""")
        con.execute("""CREATE TABLE IF NOT EXISTS app_settings (
            setting_key TEXT PRIMARY KEY, setting_value TEXT NOT NULL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS antifraud_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, client_id TEXT NOT NULL DEFAULT '',
            event_type TEXT NOT NULL, severity TEXT NOT NULL DEFAULT 'medium',
            details TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        task_cols = {row[1] for row in con.execute("PRAGMA table_info(admin_tasks)").fetchall()}
        if 'target_chat' not in task_cols:
            con.execute("ALTER TABLE admin_tasks ADD COLUMN target_chat TEXT NOT NULL DEFAULT ''")
        user_cols = {row[1] for row in con.execute("PRAGMA table_info(demo_users)").fetchall()}
        if 'status' not in user_cols:
            con.execute("ALTER TABLE demo_users ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")
        race_cols = {row[1] for row in con.execute("PRAGMA table_info(race_awards)").fetchall()}
        if 'prize_name' not in race_cols:
            con.execute("ALTER TABLE race_awards ADD COLUMN prize_name TEXT NOT NULL DEFAULT ''")
        if 'prize_image' not in race_cols:
            con.execute("ALTER TABLE race_awards ADD COLUMN prize_image TEXT NOT NULL DEFAULT ''")
        con.execute("INSERT OR IGNORE INTO app_settings(setting_key,setting_value) VALUES('free_case_enabled','1'),('free_case_reward','10'),('free_case_cooldown_hours','24')")
        default_tasks = [
            ('first_open','Первое открытие','Открой любой кейс','case',1,20),
            ('invite_one','Позови друга','Пригласи одного нового игрока','referral',1,50),
            ('daily_three','Постоянный игрок','Получи ежедневную награду три раза','daily3',3,35),
        ]
        for row in default_tasks:
            con.execute("INSERT OR IGNORE INTO admin_tasks(task_id,title,description,kind,goal,reward_g) VALUES(?,?,?,?,?,?)", row)

@app.on_event("startup")
def startup():
    init_db()
    if WEBHOOK_URL and TELEGRAM_WEBHOOK_SECRET and BOT_TOKEN:
        try:
            telegram_bot_api("setWebhook", {"url": WEBHOOK_URL, "secret_token": TELEGRAM_WEBHOOK_SECRET,
                              "allowed_updates": ["message", "pre_checkout_query"]})
        except Exception as exc:
            print(f"Telegram webhook registration failed: {exc}")

def validate_client_id(client_id: str):
    if not re.fullmatch(r"tg_[0-9]{5,15}", client_id or ""):
        raise HTTPException(status_code=400, detail="Некорректный Telegram-профиль")

def verify_telegram_init_data(init_data: str):
    if not BOT_TOKEN:
        raise HTTPException(status_code=503, detail="На сервере не настроен BOT_TOKEN")
    if not init_data:
        raise HTTPException(status_code=401, detail="Открой приложение через Telegram")
    try:
        parsed = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
        received_hash = parsed.pop("hash", "")
        if not received_hash:
            raise ValueError("missing hash")
        check_string = "\n".join(f"{key}={value}" for key, value in sorted(parsed.items()))
        secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
            raise ValueError("bad signature")
        auth_date = int(parsed.get("auth_date", "0"))
        if auth_date <= 0 or abs(time.time() - auth_date) > INIT_DATA_MAX_AGE:
            raise ValueError("expired auth")
        user = json.loads(parsed.get("user", "{}"))
        user_id = int(user.get("id", 0))
        if user_id <= 0:
            raise ValueError("missing user")
        return {"id": user_id, "first_name": str(user.get("first_name", "Игрок")),
                "username": str(user.get("username", "")), "client_id": f"tg_{user_id}"}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=401, detail="Не удалось подтвердить Telegram-пользователя") from exc

def ensure_not_blocked(client_id: str):
    with connect() as con:
        row = con.execute("SELECT status FROM demo_users WHERE client_id=?", (client_id,)).fetchone()
    if row and row["status"] == "blocked":
        raise HTTPException(status_code=403, detail="Доступ к аккаунту ограничен администрацией. Обратись в поддержку.")

def require_telegram_user(request: Request, client_id: str):
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if client_id != user["client_id"]:
        raise HTTPException(status_code=403, detail="Профиль не соответствует Telegram-аккаунту")
    ensure_not_blocked(client_id)
    return user

def telegram_bot_api(method: str, payload: dict):
    if not BOT_TOKEN:
        raise HTTPException(status_code=503, detail="Не настроен BOT_TOKEN")
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    request = urllib.request.Request(url, data=json.dumps(payload).encode(),
        headers={"Content-Type":"application/json", "User-Agent":"PuhlyGabenMiniApp/1.0"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            data = json.loads(response.read().decode())
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Telegram временно не ответил. Попробуй ещё раз.") from exc
    if not data.get("ok"):
        raise HTTPException(status_code=502, detail="Telegram не смог создать платёж")
    return data.get("result")

def ensure_user(con, client_id: str):
    con.execute("INSERT OR IGNORE INTO demo_users(client_id, balance) VALUES (?, 0)", (client_id,))

def weighted_prize():
    return secrets.SystemRandom().choices(PRIZES, weights=[p["weight"] for p in PRIZES], k=1)[0]

def get_user_balance(con, client_id):
    row = con.execute("SELECT balance FROM demo_users WHERE client_id=?", (client_id,)).fetchone()
    return int(row["balance"])

class OpenCaseRequest(BaseModel):
    client_id: str = Field(min_length=12, max_length=64)
    case_id: str
    count: int = Field(default=1, description="Допустимо только 1, 3 или 5")

class MinesStartRequest(BaseModel):
    client_id: str = Field(min_length=12, max_length=64)
    bet: int = Field(ge=1, le=1000000)
    mines: int = Field(ge=1, le=24)

class MinesRevealRequest(BaseModel):
    client_id: str = Field(min_length=12, max_length=64)
    game_id: int = Field(ge=1)
    cell: int = Field(ge=0, le=24)

class MinesCashoutRequest(BaseModel):
    client_id: str = Field(min_length=12, max_length=64)
    game_id: int = Field(ge=1)

class UpgradeRequest(BaseModel):
    client_id: str = Field(min_length=12, max_length=64)
    inventory_id: int = Field(ge=1)
    target_id: str

class SteamPurchaseRequest(BaseModel):
    client_id: str = Field(min_length=12, max_length=64)
    app_id: int = Field(ge=1, le=99999999)

class AdminBalanceRequest(BaseModel):
    client_id: str = Field(min_length=12, max_length=64)
    amount_g: int = Field(ge=-1000000, le=1000000)
    reason: str = Field(min_length=3, max_length=160)


def require_admin(request: Request):
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if user["id"] not in ADMIN_IDS:
        raise HTTPException(status_code=403, detail="Доступ только для администратора")
    return user


@app.get("/api/admin/me")
async def admin_me(request: Request):
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    return {"is_admin": user["id"] in ADMIN_IDS}


@app.get("/api/admin/overview")
async def admin_overview(request: Request):
    require_admin(request)
    with connect() as con:
        users = con.execute("SELECT COUNT(*) AS n FROM demo_users").fetchone()["n"]
        total_balance = con.execute("SELECT COALESCE(SUM(balance),0) AS n FROM demo_users").fetchone()["n"]
        paid_stars = con.execute("SELECT COALESCE(SUM(credit_g),0) AS n FROM stars_invoices WHERE status='paid'").fetchone()["n"]
        paid_invoices = con.execute("SELECT COUNT(*) AS n FROM stars_invoices WHERE status='paid'").fetchone()["n"]
        pending_invoices = con.execute("SELECT COUNT(*) AS n FROM stars_invoices WHERE status='pending'").fetchone()["n"]
        openings = con.execute("SELECT COUNT(*) n FROM demo_openings").fetchone()["n"]
        mines = con.execute("SELECT COUNT(*) n FROM demo_mines").fetchone()["n"]
        giveaways = con.execute("SELECT COUNT(*) n FROM giveaways").fetchone()["n"]
        promos = con.execute("SELECT COUNT(*) n FROM promo_codes").fetchone()["n"]
        open_risks = con.execute("SELECT COUNT(*) n FROM antifraud_events WHERE status='open'").fetchone()["n"]
        blocked_users = con.execute("SELECT COUNT(*) n FROM demo_users WHERE status='blocked'").fetchone()["n"]
        wallet_entries = con.execute("SELECT COUNT(*) n FROM wallet_ledger").fetchone()["n"]
        recent = con.execute("""SELECT t.client_id,t.amount_g,t.kind,t.description,t.created_at
            FROM balance_transactions t ORDER BY t.id DESC LIMIT 20""").fetchall()
    return {"users": users, "total_balance_g": total_balance, "stars_credited_g": paid_stars,
            "paid_invoices": paid_invoices, "pending_invoices": pending_invoices,
            "openings":openings,"mines_rounds":mines,"giveaways":giveaways,"promocodes":promos,
            "antifraud_open":open_risks,"blocked_users":blocked_users,
            "wallet_ledger_entries": wallet_entries, "wallet_mode": "live_internal",
            "recent_transactions": [dict(x) for x in recent]}


@app.get("/api/admin/wallet/audit")
async def admin_wallet_audit(request: Request, limit: int = 100):
    """Read-only reconciliation of live G balances against the append-only ledger."""
    require_admin(request)
    limit = max(1, min(int(limit), 500))
    with connect() as con:
        rows = con.execute("""SELECT u.client_id, u.balance,
            COALESCE((SELECT l.balance_after FROM wallet_ledger l
                      WHERE l.client_id=u.client_id ORDER BY l.id DESC LIMIT 1), 0) AS ledger_balance,
            (SELECT COUNT(*) FROM wallet_ledger l WHERE l.client_id=u.client_id) AS ledger_rows
            FROM demo_users u
            ORDER BY CASE WHEN u.balance != COALESCE((SELECT l.balance_after FROM wallet_ledger l
                      WHERE l.client_id=u.client_id ORDER BY l.id DESC LIMIT 1), 0) THEN 0 ELSE 1 END,
                     u.rowid DESC LIMIT ?""", (limit,)).fetchall()
        totals = con.execute("""SELECT COUNT(*) users,
            COALESCE(SUM(balance),0) balance_total FROM demo_users""").fetchone()
        mismatch = con.execute("""SELECT COUNT(*) n FROM demo_users u
            WHERE u.balance != COALESCE((SELECT l.balance_after FROM wallet_ledger l
                WHERE l.client_id=u.client_id ORDER BY l.id DESC LIMIT 1), 0)""").fetchone()["n"]
    return {"ok": True, "read_only": True, "users": int(totals["users"]),
            "balance_total_g": int(totals["balance_total"]),
            "mismatch_count": int(mismatch),
            "accounts": [{**dict(r), "consistent": int(r["balance"]) == int(r["ledger_balance"])} for r in rows]}


@app.get("/api/admin/giveaways")
async def admin_giveaways(request: Request, status: str = "all"):
    require_admin(request)
    if status not in {"all", "active", "finished"}:
        raise HTTPException(status_code=400, detail="Недопустимый статус розыгрыша")
    with connect() as con:
        if status == "all":
            rows = con.execute("""SELECT g.*,
                (SELECT COUNT(*) FROM giveaway_entries e WHERE e.giveaway_id=g.id) participants,
                (SELECT winner_client_id FROM giveaway_results r WHERE r.giveaway_id=g.id ORDER BY r.drawn_at DESC LIMIT 1) winner
                FROM giveaways g ORDER BY g.id DESC LIMIT 200""").fetchall()
        else:
            rows = con.execute("""SELECT g.*,
                (SELECT COUNT(*) FROM giveaway_entries e WHERE e.giveaway_id=g.id) participants,
                (SELECT winner_client_id FROM giveaway_results r WHERE r.giveaway_id=g.id ORDER BY r.drawn_at DESC LIMIT 1) winner
                FROM giveaways g WHERE g.status=? ORDER BY g.id DESC LIMIT 200""", (status,)).fetchall()
    return {"giveaways": [dict(r) for r in rows]}


@app.get("/api/admin/users")
async def admin_users(request: Request, q: str = ""):
    require_admin(request)
    q = q.strip()
    if q and not re.fullmatch(r"(?:tg_)?[0-9]{5,15}", q):
        raise HTTPException(status_code=400, detail="Введи Telegram ID цифрами")
    with connect() as con:
        if q:
            client_id = q if q.startswith("tg_") else f"tg_{q}"
            rows = con.execute("""SELECT u.client_id,u.balance,u.status,
                (SELECT COUNT(*) FROM balance_transactions t WHERE t.client_id=u.client_id) AS tx_count
                FROM demo_users u WHERE u.client_id=? LIMIT 20""", (client_id,)).fetchall()
        else:
            rows = con.execute("""SELECT u.client_id,u.balance,u.status,
                (SELECT COUNT(*) FROM balance_transactions t WHERE t.client_id=u.client_id) AS tx_count
                FROM demo_users u ORDER BY u.rowid DESC LIMIT 50""").fetchall()
    return {"users": [dict(x) for x in rows]}


@app.post("/api/admin/balance")
async def admin_change_balance(payload: AdminBalanceRequest, request: Request):
    admin = require_admin(request)
    validate_client_id(payload.client_id)
    if payload.amount_g == 0:
        raise HTTPException(status_code=400, detail="Сумма изменения не может быть нулевой")
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        ensure_user(con, payload.client_id)
        current = get_user_balance(con, payload.client_id)
        new_balance = current + payload.amount_g
        if new_balance < 0:
            raise HTTPException(status_code=400, detail="На балансе недостаточно средств для списания")
        reference = "admin_" + secrets.token_urlsafe(18)
        con.execute("UPDATE demo_users SET balance=? WHERE client_id=?", (new_balance, payload.client_id))
        con.execute("INSERT INTO balance_transactions(client_id,amount_g,kind,reference,description) VALUES(?,?,?,?,?)",
                    (payload.client_id, payload.amount_g, "admin_adjustment", reference, payload.reason.strip()))
        con.execute("INSERT INTO admin_audit(admin_telegram_id,target_client_id,amount_g,reason,reference) VALUES(?,?,?,?,?)",
                    (admin["id"], payload.client_id, payload.amount_g, payload.reason.strip(), reference))
        con.commit()
    except HTTPException:
        con.rollback(); raise
    except Exception as exc:
        con.rollback(); raise HTTPException(status_code=500, detail="Не удалось изменить баланс") from exc
    finally:
        con.close()
    return {"ok": True, "client_id": payload.client_id, "balance": new_balance, "reference": reference}


@app.get("/")
async def index():
    return FileResponse(WEB_DIR / "index.html")

@app.get("/api/health")
async def health():
    return {"ok": True, "app": "Пухлый Габен"}

@app.get("/api/config")
async def config():
    return {"app_name": "Пухлый Габен", "currency": "G", "demo_mode": False,
            "wallet_mode": "live_internal", "stars_to_g": STARS_TO_G,
            "cash_withdrawal_enabled": False,
            "wallet_notice": "G Coin — внутренняя валюта приложения. Пополнение подтверждается Telegram Stars; это не банковский или денежный счёт."}

@app.get("/api/wallet/ledger")
async def wallet_ledger(request: Request, limit: int = 30):
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    ensure_not_blocked(user["client_id"])
    limit = max(1, min(int(limit), 100))
    with connect() as con:
        ensure_user(con, user["client_id"])
        balance = get_user_balance(con, user["client_id"])
        rows = con.execute("""SELECT delta_g, balance_after, event_type, created_at
            FROM wallet_ledger WHERE client_id=? ORDER BY id DESC LIMIT ?""",
            (user["client_id"], limit)).fetchall()
    return {"currency": "G", "balance": balance, "entries": [dict(r) for r in rows],
            "wallet_mode": "live_internal", "cash_withdrawal_enabled": False}

@app.post("/api/auth")
async def authenticate_telegram(request: Request):
    body = await request.json()
    user = verify_telegram_init_data(str(body.get("init_data", "")))
    with connect() as con:
        ensure_user(con, user["client_id"])
        status_row = con.execute("SELECT status FROM demo_users WHERE client_id=?", (user["client_id"],)).fetchone()
        if status_row and status_row["status"] == "blocked":
            raise HTTPException(status_code=403, detail="Доступ к аккаунту ограничен администрацией. Обратись в поддержку.")
        start_param = str(body.get("start_param", "") or "")
        referrer = start_param.removeprefix("ref_")
        if re.fullmatch(r"tg_[0-9]{5,15}", referrer) and referrer != user["client_id"]:
            cur = con.execute("INSERT OR IGNORE INTO referrals(referrer_id,referred_id) VALUES(?,?)", (referrer, user["client_id"]))
            if cur.rowcount == 0:
                con.execute("INSERT INTO antifraud_events(client_id,event_type,severity,details) VALUES(?,?,?,?)", (user["client_id"], "duplicate_referral", "low", f"Повторная попытка привязки реферала от {referrer}"))
            else:
                burst=con.execute("SELECT COUNT(*) n FROM referrals WHERE referrer_id=? AND created_at>=datetime('now','-10 minutes')",(referrer,)).fetchone()["n"]
                if burst>=10:
                    con.execute("INSERT INTO antifraud_events(client_id,event_type,severity,details) VALUES(?,?,?,?)",(referrer,"referral_burst","high",f"Зафиксировано {burst} новых реферальных регистраций за 10 минут"))
        elif referrer == user["client_id"] and referrer:
            con.execute("INSERT INTO antifraud_events(client_id,event_type,severity,details) VALUES(?,?,?,?)", (user["client_id"], "self_referral", "high", "Попытка самоприглашения"))
        balance = get_user_balance(con, user["client_id"])
    return {"ok": True, "client_id": user["client_id"], "user": user, "balance": balance}

@app.get("/api/steam/search")
async def steam_store_search(q: str = "popular"):
    items = await steam_search(q)
    return {"items": items, "query": q, "country": STEAM_COUNTRY,
            "language": STEAM_LANGUAGE, "mode": "steam_reference_catalog", "purchasing_enabled": False,
            "currency": "G", "demo_conversion": "1 EUR = 100 G"}

@app.post("/api/demo/steam/purchase")
@app.post("/api/game/steam/purchase")
async def purchase_steam_game(payload: SteamPurchaseRequest, request: Request):
    # Steam Store search is informational only. Charging a user's paid G balance
    # without a supported Steam licence-delivery integration would be misleading.
    require_telegram_user(request, payload.client_id)
    raise HTTPException(status_code=501,
        detail="Покупка игр Steam временно отключена: приложение не может автоматически выдать лицензию. Открой игру непосредственно в Steam.")

@app.post("/api/admin/giveaways")
async def admin_create_giveaway(request: Request):
    require_admin(request); body=await request.json()
    title=str(body.get("title","")).strip()[:100]; prize=str(body.get("prize","")).strip()[:120]
    prize_image=str(body.get("prize_image","")).strip()[:1000]
    description=str(body.get("description","")).strip()[:400]; ends_at=str(body.get("ends_at","")).strip()
    try: datetime.datetime.fromisoformat(ends_at.replace("Z","+00:00"))
    except Exception: raise HTTPException(status_code=400,detail="Укажи корректную дату окончания")
    if not title or not prize: raise HTTPException(status_code=400,detail="Название и приз обязательны")
    with connect() as con:
        cur=con.execute("INSERT INTO giveaways(title,prize,description,ends_at,prize_image) VALUES(?,?,?,?,?)",(title,prize,description,ends_at.replace("T"," ").replace("Z",""),prize_image))
    return {"ok":True,"id":cur.lastrowid}

@app.post("/api/admin/giveaways/{giveaway_id}/draw")
async def admin_draw_giveaway(giveaway_id: int, request: Request):
    admin=require_admin(request); con=connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        event=con.execute("SELECT * FROM giveaways WHERE id=? AND status='active'",(giveaway_id,)).fetchone()
        if not event: raise HTTPException(status_code=404,detail="Активный розыгрыш не найден")
        entries=con.execute("SELECT client_id FROM giveaway_entries WHERE giveaway_id=?",(giveaway_id,)).fetchall()
        if not entries: raise HTTPException(status_code=400,detail="В розыгрыше пока нет участников")
        winner=secrets.choice(entries)["client_id"]
        con.execute("INSERT INTO giveaway_results(giveaway_id,winner_client_id,drawn_by) VALUES(?,?,?)",(giveaway_id,winner,admin["id"]))
        con.execute("UPDATE giveaways SET status='finished' WHERE id=?",(giveaway_id,))
        con.commit(); return {"ok":True,"winner":winner,"prize":event["prize"],"message":"Победитель выбран. Выдачу приза необходимо подтвердить администратору."}
    except HTTPException: con.rollback(); raise
    except sqlite3.IntegrityError: con.rollback(); raise HTTPException(status_code=409,detail="Результат уже опубликован")
    except Exception as exc: con.rollback(); raise HTTPException(status_code=500,detail="Не удалось завершить розыгрыш") from exc
    finally: con.close()

@app.post("/api/admin/race/settle")
async def admin_settle_race(request: Request):
    admin=require_admin(request); season=datetime.date.today().strftime("%Y-%m"); start=datetime.date.today().replace(day=1).isoformat()
    rewards=[500,300,150,100,75,50,40,30,20,10]; con=connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        if con.execute("SELECT 1 FROM race_awards WHERE season_key=? LIMIT 1",(season,)).fetchone(): raise HTTPException(status_code=409,detail="Гонка этого месяца уже рассчитана")
        leaders=con.execute("SELECT referrer_id,COUNT(*) invites FROM referrals WHERE created_at>=? GROUP BY referrer_id ORDER BY invites DESC,referrer_id LIMIT 10",(start,)).fetchall()
        if not leaders: raise HTTPException(status_code=400,detail="В этом месяце ещё нет приглашений")
        paid=[]
        for place,row in enumerate(leaders,1):
            prize=con.execute("SELECT item_name,image_url,reward_g FROM race_prizes WHERE place=?",(place,)).fetchone()
            reward=int(prize["reward_g"]) if prize else rewards[place-1]
            prize_name=str(prize["item_name"] or "") if prize else ""
            prize_image=str(prize["image_url"] or "") if prize else ""
            cid=row["referrer_id"]; ensure_user(con,cid)
            if reward:
                con.execute("UPDATE demo_users SET balance=balance+? WHERE client_id=?",(reward,cid))
                con.execute("INSERT INTO balance_transactions(client_id,amount_g,kind,reference,description) VALUES(?,?,?,?,?)",(cid,reward,"race_reward",f"race_{season}_{cid}",f"Награда гонки рефералов · место {place}"))
            con.execute("INSERT INTO race_awards(season_key,client_id,place,reward_g,prize_name,prize_image) VALUES(?,?,?,?,?,?)",(season,cid,place,reward,prize_name,prize_image))
            paid.append({"client_id":cid,"place":place,"reward":reward,"prize_name":prize_name,"prize_image":prize_image,"invites":row["invites"]})
        con.commit(); return {"ok":True,"season":season,"awards":paid}
    except HTTPException: con.rollback(); raise
    except Exception as exc: con.rollback(); raise HTTPException(status_code=500,detail="Не удалось начислить награды гонки") from exc
    finally: con.close()

@app.post("/api/admin/promocodes")
async def admin_create_promo(request: Request):
    require_admin(request); body=await request.json()
    code=re.sub(r"[^A-Z0-9_-]","",str(body.get("code","")).upper())[:40]
    percent=int(body.get("percent",0)); max_uses=int(body.get("max_uses",0))
    if len(code)<3 or not 1<=percent<=100 or not 0<=max_uses<=100000: raise HTTPException(status_code=400,detail="Проверь код, процент и лимит")
    try:
        with connect() as con: con.execute("INSERT INTO promo_codes(code,percent,max_uses) VALUES(?,?,?)",(code,percent,max_uses))
    except sqlite3.IntegrityError: raise HTTPException(status_code=409,detail="Такой промокод уже существует")
    return {"ok":True,"code":code,"percent":percent}

# ---------------- EXTENDED ADMIN CONTROL CENTER ----------------
@app.get("/api/admin/skin-catalog")
async def admin_skin_catalog(request: Request, q: str = "", limit: int = 100):
    require_admin(request)
    try:
        rows = get_cs2_skins()
    except Exception:
        raise HTTPException(status_code=503, detail="Каталог CS2 временно недоступен. Попробуй обновить позже.")
    query = q.strip().casefold()
    filtered = [x for x in rows if not query or query in x["name"].casefold() or query in x["rarity"].casefold()]
    return {"items": [{"id":x["id"],"name":x["name"],"rarity":x["rarity"],"image":x["image"],"rarity_color":x["rarity_color"]} for x in filtered[:max(1,min(limit,250))]], "count":len(filtered), "prices_included":False}

@app.get("/api/admin/control-center")
async def admin_control_center(request: Request):
    require_admin(request)
    with connect() as con:
        promos=[dict(x) for x in con.execute("SELECT code,percent,max_uses,uses,active,created_at FROM promo_codes ORDER BY created_at DESC LIMIT 100")]
        race=[dict(x) for x in con.execute("SELECT place,item_name,image_url,reward_g FROM race_prizes ORDER BY place")]
        tasks=[dict(x) for x in con.execute("SELECT task_id,title,description,kind,goal,reward_g,active FROM admin_tasks ORDER BY created_at DESC")]
        settings={x["setting_key"]:x["setting_value"] for x in con.execute("SELECT setting_key,setting_value FROM app_settings")}
        risks=[dict(x) for x in con.execute("SELECT id,client_id,event_type,severity,details,status,created_at FROM antifraud_events ORDER BY id DESC LIMIT 100")]
        giveaways=[dict(x) for x in con.execute("SELECT g.id,g.title,g.prize,g.prize_image,g.description,g.ends_at,g.status,(SELECT COUNT(*) FROM giveaway_entries e WHERE e.giveaway_id=g.id) participants FROM giveaways g ORDER BY g.id DESC LIMIT 50")]
        blocked=[dict(x) for x in con.execute("SELECT client_id,balance,status FROM demo_users WHERE status='blocked' ORDER BY client_id LIMIT 100")]
    return {"promos":promos,"race_prizes":race,"tasks":tasks,"settings":settings,"antifraud":risks,"giveaways":giveaways,"blocked_users":blocked}

@app.post("/api/admin/race/prizes")
async def admin_save_race_prizes(request: Request):
    require_admin(request); body=await request.json(); prizes=body.get("prizes",[])
    if not isinstance(prizes,list) or len(prizes)>10: raise HTTPException(status_code=400,detail="Нужно передать до 10 призовых мест")
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        for p in prizes:
            place=int(p.get("place",0)); name=str(p.get("item_name","")).strip()[:180]; image=str(p.get("image_url","")).strip()[:1000]; reward=int(p.get("reward_g",0))
            if not 1<=place<=10 or reward<0 or reward>1000000: raise HTTPException(status_code=400,detail="Проверь место и денежную награду")
            con.execute("INSERT INTO race_prizes(place,item_name,image_url,reward_g) VALUES(?,?,?,?) ON CONFLICT(place) DO UPDATE SET item_name=excluded.item_name,image_url=excluded.image_url,reward_g=excluded.reward_g",(place,name,image,reward))
    return {"ok":True,"saved":len(prizes)}

@app.post("/api/admin/tasks")
async def admin_save_task(request: Request):
    require_admin(request); b=await request.json()
    task_id=re.sub(r"[^a-z0-9_-]","",str(b.get("task_id","")).lower())[:40]
    title=str(b.get("title","")).strip()[:100]; desc=str(b.get("description","")).strip()[:300]
    kind=str(b.get("kind","case")); goal=int(b.get("goal",1)); reward=int(b.get("reward_g",0)); target_chat=str(b.get("target_chat","")).strip()[:120]
    if len(task_id)<3 or not title or kind not in {"case","referral","daily3","subscription","giveaway"} or not 1<=goal<=100000 or not 0<=reward<=100000: raise HTTPException(status_code=400,detail="Проверь параметры задания")
    if kind=="subscription" and not target_chat: raise HTTPException(status_code=400,detail="Для проверки подписки укажи @username или chat_id канала")
    if kind=="giveaway":
        try: giveaway_id=int(target_chat)
        except (TypeError,ValueError): raise HTTPException(status_code=400,detail="Для задания участия укажи числовой ID внутреннего розыгрыша")
        with connect() as check_con:
            if not check_con.execute("SELECT 1 FROM giveaways WHERE id=?",(giveaway_id,)).fetchone(): raise HTTPException(status_code=404,detail="Внутренний розыгрыш с таким ID не найден")
    with connect() as con:
        con.execute("INSERT INTO admin_tasks(task_id,title,description,kind,goal,reward_g,active,target_chat) VALUES(?,?,?,?,?,?,1,?) ON CONFLICT(task_id) DO UPDATE SET title=excluded.title,description=excluded.description,kind=excluded.kind,goal=excluded.goal,reward_g=excluded.reward_g,target_chat=excluded.target_chat,active=1",(task_id,title,desc,kind,goal,reward,target_chat))
    return {"ok":True,"task_id":task_id}

@app.post("/api/admin/tasks/{task_id}/toggle")
async def admin_toggle_task(task_id: str, request: Request):
    require_admin(request); b=await request.json(); active=1 if b.get("active") else 0
    with connect() as con: cur=con.execute("UPDATE admin_tasks SET active=? WHERE task_id=?",(active,task_id))
    if not cur.rowcount: raise HTTPException(status_code=404,detail="Задание не найдено")
    return {"ok":True,"active":bool(active)}

@app.post("/api/admin/free-case")
async def admin_free_case(request: Request):
    require_admin(request); b=await request.json()
    enabled="1" if b.get("enabled") else "0"; reward=int(b.get("reward_g",10)); cooldown=int(b.get("cooldown_hours",24))
    if not 0<=reward<=100000 or not 1<=cooldown<=720: raise HTTPException(status_code=400,detail="Проверь награду и интервал")
    with connect() as con:
        con.executemany("INSERT INTO app_settings(setting_key,setting_value) VALUES(?,?) ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value",[("free_case_enabled",enabled),("free_case_reward",str(reward)),("free_case_cooldown_hours",str(cooldown))])
    return {"ok":True,"enabled":enabled=="1","reward_g":reward,"cooldown_hours":cooldown}

@app.post("/api/admin/promocodes/{code}/toggle")
async def admin_toggle_promo(code: str, request: Request):
    require_admin(request); b=await request.json(); active=1 if b.get("active") else 0
    with connect() as con: cur=con.execute("UPDATE promo_codes SET active=? WHERE code=?",(active,code.upper()))
    if not cur.rowcount: raise HTTPException(status_code=404,detail="Промокод не найден")
    return {"ok":True,"active":bool(active)}

@app.get("/api/admin/antifraud")
async def admin_antifraud(request: Request, status: str = "open"):
    require_admin(request)
    with connect() as con:
        rows=con.execute("SELECT id,client_id,event_type,severity,details,status,created_at FROM antifraud_events WHERE (?='all' OR status=?) ORDER BY id DESC LIMIT 200",(status,status)).fetchall()
    return {"events":[dict(x) for x in rows]}

@app.post("/api/admin/antifraud/{event_id}/resolve")
async def admin_resolve_antifraud(event_id: int, request: Request):
    require_admin(request); b=await request.json(); status="resolved" if b.get("resolved",True) else "open"
    with connect() as con: cur=con.execute("UPDATE antifraud_events SET status=? WHERE id=?",(status,event_id))
    if not cur.rowcount: raise HTTPException(status_code=404,detail="Событие не найдено")
    return {"ok":True,"status":status}

@app.post("/api/admin/users/{client_id}/status")
async def admin_user_status(client_id: str, request: Request):
    admin=require_admin(request); b=await request.json(); status="blocked" if b.get("blocked") else "active"
    validate_client_id(client_id)
    with connect() as con:
        con.execute("UPDATE demo_users SET status=? WHERE client_id=?",(status,client_id))
        con.execute("INSERT INTO antifraud_events(client_id,event_type,severity,details,status) VALUES(?,?,?,?,?)",(client_id,"admin_moderation","high",f"Статус изменён на {status} администратором {admin['id']}","resolved"))
    return {"ok":True,"status":status}

class StarsInvoiceRequest(BaseModel):
    stars: int = Field(ge=1, le=10000)
    promo_code: str = Field(default="", max_length=40)

@app.post("/api/stars/create-invoice")
async def create_stars_invoice(payload: StarsInvoiceRequest, request: Request):
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if not WEBHOOK_URL or not TELEGRAM_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Пополнение временно не настроено: администратору нужно указать WEBHOOK_URL и TELEGRAM_WEBHOOK_SECRET")
    stars = int(payload.stars)
    # Release promo reservations from abandoned unpaid invoices after 30 minutes.
    with connect() as cleanup:
        stale = cleanup.execute("SELECT pu.code,pu.invoice_payload FROM promo_uses pu JOIN stars_invoices si ON si.payload=pu.invoice_payload WHERE si.status='pending' AND datetime(si.created_at)<datetime('now','-30 minutes')").fetchall()
        for item in stale:
            cleanup.execute("DELETE FROM promo_uses WHERE invoice_payload=?",(item["invoice_payload"],))
            cleanup.execute("UPDATE promo_codes SET uses=MAX(0,uses-1) WHERE code=?",(item["code"],))
            cleanup.execute("UPDATE stars_invoices SET status='expired' WHERE payload=?",(item["invoice_payload"],))
    code = payload.promo_code.strip().upper()
    percent = 0
    if code:
        with connect() as con:
            promo = con.execute("SELECT * FROM promo_codes WHERE code=? AND active=1", (code,)).fetchone()
            if not promo: raise HTTPException(status_code=400, detail="Промокод не найден или отключён")
            if promo["max_uses"] and promo["uses"] >= promo["max_uses"]: raise HTTPException(status_code=400, detail="Лимит использований промокода исчерпан")
            if con.execute("SELECT 1 FROM promo_uses WHERE code=? AND client_id=?", (code,user["client_id"])).fetchone(): raise HTTPException(status_code=409, detail="Ты уже использовал этот промокод")
            percent=int(promo["percent"])
    credit_g = int(math.floor(stars * STARS_TO_G * (100 + percent) / 100))
    payment_payload = "pgstars_" + secrets.token_urlsafe(24)
    with connect() as con:
        con.execute("INSERT INTO stars_invoices(payload,client_id,telegram_user_id,stars,credit_g,promo_code) VALUES(?,?,?,?,?,?)",
                    (payment_payload, user["client_id"], user["id"], stars, credit_g, code))
        if code:
            try:
                con.execute("INSERT INTO promo_uses(code,client_id,invoice_payload) VALUES(?,?,?)",(code,user["client_id"],payment_payload))
                con.execute("UPDATE promo_codes SET uses=uses+1 WHERE code=?",(code,))
            except sqlite3.IntegrityError:
                raise HTTPException(status_code=409,detail="Промокод уже использован")
    try:
        invoice_url = telegram_bot_api("createInvoiceLink", {
            "title": f"Пополнение {credit_g} G",
            "description": f"Зачисление {credit_g} G на баланс Пухлого Габена",
            "payload": payment_payload,
            "provider_token": "",
            "currency": "XTR",
            "prices": [{"label": f"{stars} Telegram Stars", "amount": stars}]
        })
    except HTTPException:
        # Do not leave a failed invoice holding a promo-code reservation.
        # Mark it terminal before releasing the reservation so it can never
        # later be credited by a delayed/duplicated webhook.
        with connect() as con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("UPDATE stars_invoices SET status='failed' WHERE payload=? AND status='pending'", (payment_payload,))
            reserved = con.execute("SELECT code FROM promo_uses WHERE invoice_payload=?", (payment_payload,)).fetchone()
            if reserved:
                con.execute("DELETE FROM promo_uses WHERE invoice_payload=?", (payment_payload,))
                con.execute("UPDATE promo_codes SET uses=MAX(0,uses-1) WHERE code=?", (reserved["code"],))
            con.commit()
        raise
    return {"ok": True, "invoice_url": invoice_url, "stars": stars,
            "credit_g": credit_g, "rate": STARS_TO_G}

@app.post("/api/telegram/webhook")
async def telegram_webhook(request: Request):
    if not TELEGRAM_WEBHOOK_SECRET or not hmac.compare_digest(
        request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""), TELEGRAM_WEBHOOK_SECRET):
        raise HTTPException(status_code=403, detail="Forbidden")
    update = await request.json()
    pre = update.get("pre_checkout_query")
    if pre:
        payload = str(pre.get("invoice_payload", ""))
        valid = False
        with connect() as con:
            row = con.execute("SELECT stars,telegram_user_id,status FROM stars_invoices WHERE payload=?", (payload,)).fetchone()
        if row and row["status"] == "pending" and int(pre.get("from", {}).get("id", 0)) == int(row["telegram_user_id"]):
            valid = int(pre.get("total_amount", 0)) == int(row["stars"]) and pre.get("currency") == "XTR"
        telegram_bot_api("answerPreCheckoutQuery", {
            "pre_checkout_query_id": pre["id"],
            "ok": valid,
            **({} if valid else {"error_message": "Платёж не найден или его сумма не совпадает. Создай новый счёт."})
        })
        return {"ok": True}
    message = update.get("message") or update.get("edited_message") or {}
    failed = message.get("failed_payment")
    if failed:
        payload=str(failed.get("invoice_payload", ""))
        with connect() as con:
            promo=con.execute("SELECT code FROM promo_uses WHERE invoice_payload=?",(payload,)).fetchone()
            if promo:
                con.execute("DELETE FROM promo_uses WHERE invoice_payload=?",(payload,))
                con.execute("UPDATE promo_codes SET uses=MAX(0,uses-1) WHERE code=?",(promo["code"],))
        return {"ok":True}
    payment = message.get("successful_payment")
    if payment:
        payload = str(payment.get("invoice_payload", ""))
        charge_id = str(payment.get("telegram_payment_charge_id", ""))
        payer_id = int((message.get("from") or {}).get("id", 0))
        stars = int(payment.get("total_amount", 0))
        if payment.get("currency") != "XTR" or not charge_id:
            return {"ok": True, "ignored": True}
        with connect() as con:
            con.execute("BEGIN IMMEDIATE")
            invoice = con.execute("SELECT * FROM stars_invoices WHERE payload=?", (payload,)).fetchone()
            if invoice and invoice["status"] == "pending" and int(invoice["telegram_user_id"]) == payer_id and int(invoice["stars"]) == stars:
                credit_g = int(invoice["credit_g"])
                con.execute("UPDATE demo_users SET balance=balance+? WHERE client_id=?", (credit_g, invoice["client_id"]))
                con.execute("UPDATE stars_invoices SET status='paid',telegram_charge_id=?,paid_at=CURRENT_TIMESTAMP WHERE id=?",
                            (charge_id, invoice["id"]))
                con.execute("INSERT OR IGNORE INTO balance_transactions(client_id,amount_g,kind,reference,description) VALUES(?,?,?,?,?)",
                            (invoice["client_id"], credit_g, "stars_deposit", charge_id, f"Пополнение {stars} Telegram Stars"))
            con.commit()
    return {"ok": True}


DAILY_REWARDS = [10, 15, 20, 25, 35, 50, 100]
TASKS = [
    {"id":"first_case", "title":"Первое открытие", "description":"Открой любой кейс", "reward":20, "kind":"case"},
    {"id":"invite_friend", "title":"Позови друга", "description":"Пригласи одного нового игрока", "reward":50, "kind":"referral"},
    {"id":"daily_3", "title":"Постоянный игрок", "description":"Забери ежедневную награду три раза", "reward":35, "kind":"daily3"},
]

@app.get("/api/features/overview")
async def features_overview(request: Request):
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    cid = user["client_id"]
    ensure_not_blocked(cid)
    today = datetime.date.today().isoformat()
    with connect() as con:
        ensure_user(con, cid)
        daily = con.execute("SELECT * FROM daily_claims WHERE client_id=?", (cid,)).fetchone()
        referrals = con.execute("SELECT COUNT(*) n FROM referrals WHERE referrer_id=?", (cid,)).fetchone()["n"]
        claimed = {r["task_id"] for r in con.execute("SELECT task_id FROM task_claims WHERE client_id=?", (cid,)).fetchall()}
        cases = con.execute("SELECT COUNT(*) n FROM demo_openings WHERE client_id=?", (cid,)).fetchone()["n"]
        task_rows=[]
        configured_tasks = con.execute("SELECT task_id id,title,description,kind,goal,reward_g reward,target_chat FROM admin_tasks WHERE active=1 ORDER BY created_at,id").fetchall()
        for task_row in configured_tasks:
            task=dict(task_row)
            if task["kind"]=="case": progress=cases
            elif task["kind"]=="referral": progress=referrals
            elif task["kind"]=="subscription":
                try:
                    member=telegram_bot_api("getChatMember",{"chat_id":task["target_chat"],"user_id":user["id"]})
                    progress=1 if member.get("status") in {"creator","administrator","member"} or (member.get("status")=="restricted" and member.get("is_member")) else 0
                except HTTPException: progress=0
            elif task["kind"]=="giveaway":
                try: giveaway_id=int(task["target_chat"])
                except (TypeError,ValueError): giveaway_id=0
                progress=1 if giveaway_id and con.execute("SELECT 1 FROM giveaway_entries WHERE giveaway_id=? AND client_id=?",(giveaway_id,cid)).fetchone() else 0
            else: progress=int(daily["total_claims"]) if daily else 0
            goal = 1 if task["kind"] in {"subscription","giveaway"} else int(task["goal"])
            task_rows.append({**task,"progress":min(progress,goal),"goal":goal,"claimed":task["id"] in claimed,"completed":progress>=goal})
        season_start=datetime.date.today().replace(day=1).isoformat()
        leaderboard=con.execute("SELECT r.referrer_id,COUNT(*) invites FROM referrals r WHERE r.created_at>=? GROUP BY r.referrer_id ORDER BY invites DESC, r.referrer_id LIMIT 20",(season_start,)).fetchall()
        events=con.execute("SELECT g.id,g.title,g.prize,g.prize_image,g.description,g.ends_at,(SELECT COUNT(*) FROM giveaway_entries e WHERE e.giveaway_id=g.id) participants, EXISTS(SELECT 1 FROM giveaway_entries e WHERE e.giveaway_id=g.id AND e.client_id=?) joined FROM giveaways g WHERE g.status='active' AND g.ends_at>CURRENT_TIMESTAMP ORDER BY g.ends_at",(cid,)).fetchall()
        entry_count=con.execute("SELECT COUNT(*) n FROM referrals WHERE referrer_id=?",(cid,)).fetchone()["n"]
        opening_count=con.execute("SELECT COUNT(*) n FROM demo_openings WHERE client_id=?",(cid,)).fetchone()["n"]
        mine_count=con.execute("SELECT COUNT(*) n FROM demo_mines WHERE client_id=?",(cid,)).fetchone()["n"]
    streak = int(daily["streak"]) if daily and daily["last_claim_date"]==today else (int(daily["streak"]) if daily and daily["last_claim_date"]==(datetime.date.today()-datetime.timedelta(days=1)).isoformat() else 0)
    score=opening_count+mine_count*2+entry_count*10
    rank="НОВИЧОК" if score<5 else "БРОНЗА" if score<20 else "СЕРЕБРО" if score<50 else "ЗОЛОТО" if score<120 else "ЭЛИТА"
    with connect() as settings_con:
        settings={r["setting_key"]:r["setting_value"] for r in settings_con.execute("SELECT setting_key,setting_value FROM app_settings")}
        race_prizes=[dict(r) for r in settings_con.execute("SELECT place,item_name,image_url,reward_g FROM race_prizes ORDER BY place")]
    daily_reward=int(settings.get("free_case_reward",10))
    cooldown_hours=max(1,int(settings.get("free_case_cooldown_hours",24)))
    cooldown_remaining=0
    if daily and daily["last_claim_at"]:
        try: cooldown_remaining=max(0,int(cooldown_hours*3600-(datetime.datetime.utcnow()-datetime.datetime.fromisoformat(daily["last_claim_at"])).total_seconds()))
        except ValueError: pass
    return {"daily":{"streak":streak,"claimed_today":bool(daily and daily["last_claim_date"]==today),"cooldown_remaining":cooldown_remaining,"next_reward":daily_reward,"rewards":[daily_reward]*7,"enabled":settings.get("free_case_enabled","1")=="1"},"tasks":task_rows,"referrals":{"count":entry_count,"link":f"https://t.me/{os.getenv('BOT_USERNAME','') or 'YOUR_BOT'}?startapp=ref_{cid}"},"leaderboard":[dict(x) for x in leaderboard],"race_prizes":race_prizes,"giveaways":[dict(x) for x in events],"profile":{"rank":rank,"score":score,"openings":opening_count,"mines":mine_count,"referrals":entry_count},"demo_mode":False,"wallet_mode":"live_internal"}

@app.post("/api/daily/claim")
async def claim_daily(request: Request):
    user=verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data","")); cid=user["client_id"]
    ensure_not_blocked(cid)
    today=datetime.date.today(); today_s=today.isoformat(); yesterday=(today-datetime.timedelta(days=1)).isoformat()
    con=connect()
    try:
        con.execute("BEGIN IMMEDIATE"); ensure_user(con,cid)
        settings={r["setting_key"]:r["setting_value"] for r in con.execute("SELECT setting_key,setting_value FROM app_settings")}
        if settings.get("free_case_enabled","1") != "1": raise HTTPException(status_code=403,detail="Бесплатная награда временно отключена")
        row=con.execute("SELECT * FROM daily_claims WHERE client_id=?",(cid,)).fetchone()
        cooldown_hours=max(1,int(settings.get("free_case_cooldown_hours",24)))
        now_dt=datetime.datetime.utcnow()
        if row and not row["last_claim_at"] and row["last_claim_date"]==today_s:
            raise HTTPException(status_code=409,detail="Ежедневная награда уже получена сегодня")
        if row and row["last_claim_at"]:
            try:
                last_dt=datetime.datetime.fromisoformat(row["last_claim_at"])
                remaining=cooldown_hours*3600-(now_dt-last_dt).total_seconds()
                if remaining>0: raise HTTPException(status_code=409,detail=f"Следующая награда будет доступна через {int(remaining//3600)} ч. {int((remaining%3600)//60)} мин.")
            except ValueError: pass
        streak=min(7,(int(row["streak"])+1 if row and row["last_claim_date"]==yesterday else 1))
        reward=int(settings.get("free_case_reward", DAILY_REWARDS[streak-1])) if settings.get("free_case_reward") is not None else DAILY_REWARDS[streak-1]
        if row: con.execute("UPDATE daily_claims SET streak=?,last_claim_date=?,last_claim_at=?,total_claims=total_claims+1 WHERE client_id=?",(streak,today_s,now_dt.isoformat(timespec="seconds"),cid))
        else: con.execute("INSERT INTO daily_claims(client_id,streak,last_claim_date,total_claims,last_claim_at) VALUES(?,?,?,1,?)",(cid,streak,today_s,now_dt.isoformat(timespec="seconds")))
        con.execute("UPDATE demo_users SET balance=balance+? WHERE client_id=?",(reward,cid))
        con.execute("INSERT INTO balance_transactions(client_id,amount_g,kind,reference,description) VALUES(?,?,?,?,?)",(cid,reward,"daily_reward",f"daily_{cid}_{today_s}",f"Ежедневная награда · день {streak}"))
        balance=get_user_balance(con,cid); con.commit()
        return {"ok":True,"reward":reward,"streak":streak,"balance":balance,"demo_mode":False,"wallet_mode":"live_internal"}
    except HTTPException: con.rollback(); raise
    except Exception as exc: con.rollback(); raise HTTPException(status_code=500,detail="Не удалось получить награду") from exc
    finally: con.close()

@app.post("/api/tasks/claim")
async def claim_task(request: Request):
    body=await request.json(); cid=str(body.get("client_id","")); user=require_telegram_user(request,cid)
    task_id=str(body.get("task_id",""))
    with connect() as lookup:
        task_row=lookup.execute("SELECT task_id id,title,description,kind,goal,reward_g reward,target_chat FROM admin_tasks WHERE task_id=? AND active=1",(task_id,)).fetchone()
    task=dict(task_row) if task_row else None
    if not task: raise HTTPException(status_code=404,detail="Задание не найдено")
    con=connect()
    try:
        con.execute("BEGIN IMMEDIATE"); ensure_user(con,cid)
        if task["kind"]=="case": progress=con.execute("SELECT COUNT(*) n FROM demo_openings WHERE client_id=?",(cid,)).fetchone()["n"]
        elif task["kind"]=="referral": progress=con.execute("SELECT COUNT(*) n FROM referrals WHERE referrer_id=?",(cid,)).fetchone()["n"]
        elif task["kind"]=="subscription":
            member=telegram_bot_api("getChatMember",{"chat_id":task["target_chat"],"user_id":user["id"]})
            progress=1 if member.get("status") in {"creator","administrator","member"} or (member.get("status")=="restricted" and member.get("is_member")) else 0
        elif task["kind"]=="giveaway":
            try: giveaway_id=int(task["target_chat"])
            except (TypeError,ValueError): giveaway_id=0
            progress=1 if giveaway_id and con.execute("SELECT 1 FROM giveaway_entries WHERE giveaway_id=? AND client_id=?",(giveaway_id,cid)).fetchone() else 0
        else:
            r=con.execute("SELECT total_claims FROM daily_claims WHERE client_id=?",(cid,)).fetchone(); progress=int(r["total_claims"]) if r else 0
        required=1 if task["kind"] in {"subscription","giveaway"} else int(task["goal"])
        if progress < required: raise HTTPException(status_code=400,detail="Сначала выполни условия задания")
        con.execute("INSERT INTO task_claims(client_id,task_id,reward_g) VALUES(?,?,?)",(cid,task_id,task["reward"]))
        con.execute("UPDATE demo_users SET balance=balance+? WHERE client_id=?",(task["reward"],cid))
        con.execute("INSERT INTO balance_transactions(client_id,amount_g,kind,reference,description) VALUES(?,?,?,?,?)",(cid,task["reward"],"task_reward",f"task_{cid}_{task_id}",f"Награда за задание: {task['title']}"))
        balance=get_user_balance(con,cid); con.commit(); return {"ok":True,"reward":task["reward"],"balance":balance}
    except sqlite3.IntegrityError: con.rollback(); raise HTTPException(status_code=409,detail="Награда уже получена")
    except HTTPException: con.rollback(); raise
    except Exception as exc: con.rollback(); raise HTTPException(status_code=500,detail="Не удалось получить награду") from exc
    finally: con.close()

class RandomPlayRequest(BaseModel):
    client_id: str = Field(min_length=12,max_length=64)
    bet: int = Field(ge=1,le=100000)

@app.post("/api/demo/random/play")
@app.post("/api/game/random/play")
async def random_play(payload: RandomPlayRequest, request: Request):
    require_telegram_user(request,payload.client_id); con=connect()
    try:
        con.execute("BEGIN IMMEDIATE"); ensure_user(con,payload.client_id)
        balance=get_user_balance(con,payload.client_id)
        if payload.bet>balance: raise HTTPException(status_code=400,detail="Недостаточно G для ставки")
        won=secrets.randbelow(10000)<3500; payout=payload.bet*2 if won else 0
        con.execute("UPDATE demo_users SET balance=balance-?+? WHERE client_id=?",(payload.bet,payout,payload.client_id))
        ref=f"random_{secrets.token_urlsafe(18)}"
        con.execute("INSERT INTO balance_transactions(client_id,amount_g,kind,reference,description) VALUES(?,?,?,?,?)",(payload.client_id,-payload.bet,"random_bet",ref+"_bet","Ставка в Рандоме"))
        if payout: con.execute("INSERT INTO balance_transactions(client_id,amount_g,kind,reference,description) VALUES(?,?,?,?,?)",(payload.client_id,payout,"random_win",ref+"_win","Выигрыш в Рандоме x2"))
        balance=get_user_balance(con,payload.client_id); con.commit()
        return {"ok":True,"won":won,"bet":payload.bet,"payout":payout,"multiplier":2 if won else 0,"balance":balance,"demo_mode":True}
    except HTTPException: con.rollback(); raise
    except Exception as exc: con.rollback(); raise HTTPException(status_code=500,detail="Ошибка раунда") from exc
    finally: con.close()

@app.post("/api/giveaways/{giveaway_id}/join")
async def join_giveaway(giveaway_id: int, request: Request):
    user=verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data","")); cid=user["client_id"]
    ensure_not_blocked(cid)
    with connect() as con:
        event=con.execute("SELECT id FROM giveaways WHERE id=? AND status='active' AND ends_at>CURRENT_TIMESTAMP",(giveaway_id,)).fetchone()
        if not event: raise HTTPException(status_code=404,detail="Розыгрыш завершён или не найден")
        try: con.execute("INSERT INTO giveaway_entries(giveaway_id,client_id) VALUES(?,?)",(giveaway_id,cid))
        except sqlite3.IntegrityError: raise HTTPException(status_code=409,detail="Ты уже участвуешь")
        count=con.execute("SELECT COUNT(*) n FROM giveaway_entries WHERE giveaway_id=?",(giveaway_id,)).fetchone()["n"]
    return {"ok":True,"participants":count}

@app.get("/api/demo/state")
@app.get("/api/game/state")
async def demo_state(client_id: str, request: Request):
    require_telegram_user(request, client_id)
    with connect() as con:
        ensure_user(con, client_id)
        user = con.execute("SELECT balance FROM demo_users WHERE client_id=?", (client_id,)).fetchone()
        inventory = con.execute(
            "SELECT id, item_name, rarity, value, image_url, created_at FROM demo_inventory WHERE client_id=? ORDER BY id DESC LIMIT 100",
            (client_id,)
        ).fetchall()
        owned_games = con.execute(
            "SELECT app_id,game_name,price_g,steam_price_text,steam_url,purchased_at FROM demo_owned_games WHERE client_id=? ORDER BY id DESC LIMIT 100",
            (client_id,)
        ).fetchall()
        purchase_history = con.execute(
            "SELECT app_id,game_name,amount_g,balance_after,steam_price_text,created_at FROM demo_game_purchases WHERE client_id=? ORDER BY id DESC LIMIT 100",
            (client_id,)
        ).fetchall()
        transactions = con.execute(
            "SELECT amount_g,kind,description,created_at FROM balance_transactions WHERE client_id=? ORDER BY id DESC LIMIT 100",
            (client_id,)
        ).fetchall()
    return {"balance": user["balance"], "inventory": [dict(row) for row in inventory],
            "owned_games": [dict(row) for row in owned_games],
            "purchase_history": [dict(row) for row in purchase_history],
            "transactions": [dict(row) for row in transactions], "demo_mode": False,
            "wallet_mode": "live_internal", "cash_withdrawal_enabled": False}

@app.post("/api/demo/open-case")
@app.post("/api/game/open-case")
async def demo_open_case(payload: OpenCaseRequest, request: Request):
    require_telegram_user(request, payload.client_id)
    if payload.count not in (1, 3, 5):
        raise HTTPException(status_code=400, detail="Можно открыть только 1, 3 или 5 кейсов за раз")
    case = CASES.get(payload.case_id)
    if not case:
        raise HTTPException(status_code=404, detail="Кейс не найден")
    try:
        prizes = [choose_cs2_prize(case["price"]) for _ in range(payload.count)]
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Каталог скинов CS2 временно недоступен. Попробуй позже.") from exc
    total_cost = int(case["price"]) * int(payload.count)
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        ensure_user(con, payload.client_id)
        user = con.execute("SELECT balance FROM demo_users WHERE client_id=?", (payload.client_id,)).fetchone()
        if user["balance"] < total_cost:
            raise HTTPException(status_code=400, detail="Недостаточно G Coin на балансе")
        con.execute("UPDATE demo_users SET balance=balance-? WHERE client_id=?", (total_cost, payload.client_id))
        con.executemany("INSERT INTO demo_inventory(client_id,item_name,rarity,value,image_url) VALUES(?,?,?,?,?)",
                        [(payload.client_id, p["name"], p["rarity"], p["value"], p.get("image", "")) for p in prizes])
        con.executemany("INSERT INTO demo_openings(client_id,case_id,cost,item_name,item_value) VALUES(?,?,?,?,?)",
                        [(payload.client_id, payload.case_id, case["price"], p["name"], p["value"]) for p in prizes])
        con.execute("INSERT INTO balance_transactions(client_id,amount_g,kind,reference,description) VALUES(?,?,?,?,?)",
                    (payload.client_id, -total_cost, "case_open", f"case_{secrets.token_urlsafe(18)}", f"Открытие кейса {case['name']} ×{payload.count}"))
        balance = get_user_balance(con, payload.client_id)
        con.commit()
    except HTTPException:
        con.rollback()
        raise
    except Exception:
        con.rollback()
        raise HTTPException(status_code=500, detail="Не удалось открыть кейс")
    finally:
        con.close()
    return {"ok": True, "balance": balance, "case": case["name"], "cost": total_cost,
            "count": payload.count,
            "prizes": [{k: p.get(k) for k in ("id", "name", "rarity", "value", "emoji", "image")} for p in prizes],
            "prize": {k: prizes[-1].get(k) for k in ("id", "name", "rarity", "value", "emoji", "image")},
            "demo_mode": True}

@app.get("/api/demo/cases")
@app.get("/api/game/cases")
async def demo_cases():
    import asyncio
    try:
        crates = await asyncio.to_thread(get_cs2_crates)
        by_name = {x["name"].casefold():x for x in crates}
        rows=[]
        for case_id, config in CASES.items():
            match=by_name.get(config["name"].casefold())
            if not match:
                match=next((x for x in crates if config["name"].casefold() in x["name"].casefold() or x["name"].casefold() in config["name"].casefold()),None)
            rows.append({"id":case_id,"name":config["name"],"image":match["image"] if match else ""})
        return {"items": rows, "source": "ByMykel CSGO-API", "demo_prices": True}
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Изображения кейсов CS2 временно недоступны") from exc

@app.get("/api/demo/catalog")
@app.get("/api/game/catalog")
async def demo_catalog():
    import asyncio
    try:
        items = await asyncio.to_thread(get_cs2_skins)
        return {"items": items, "source": "ByMykel CSGO-API", "demo_mode": True,
                "value_note": "G values are illustrative rarity tiers, not live market prices."}
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Каталог CS2 временно недоступен. Попробуй обновить страницу.") from exc

@app.post("/api/demo/upgrade")
@app.post("/api/game/upgrade")
async def demo_upgrade(payload: UpgradeRequest, request: Request):
    require_telegram_user(request, payload.client_id)
    try:
        target = next((x for x in get_cs2_skins() if x["id"] == payload.target_id), None)
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Каталог CS2 временно недоступен") from exc
    if target is None:
        raise HTTPException(status_code=404, detail="Целевой предмет не найден")
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        ensure_user(con, payload.client_id)
        source = con.execute(
            "SELECT id,item_name,rarity,value,image_url FROM demo_inventory WHERE id=? AND client_id=?",
            (payload.inventory_id, payload.client_id)
        ).fetchone()
        if source is None:
            raise HTTPException(status_code=404, detail="Предмет не найден в инвентаре")
        if int(source["value"]) >= int(target["value"]):
            raise HTTPException(status_code=400, detail="Цель должна быть дороже выбранного предмета")
        # Demo chance: source/target ratio with 70% RTP factor, capped at 90%.
        chance = min(70.0, (int(source["value"]) / int(target["value"])) * 70.0)
        won = secrets.SystemRandom().random() * 100 < chance
        con.execute("DELETE FROM demo_inventory WHERE id=? AND client_id=?", (payload.inventory_id, payload.client_id))
        if won:
            con.execute(
                "INSERT INTO demo_inventory(client_id,item_name,rarity,value,image_url) VALUES(?,?,?,?,?)",
                (payload.client_id, target["name"], target["rarity"], target["value"], target.get("image", ""))
            )
        balance = get_user_balance(con, payload.client_id)
        if won:
            new_item = con.execute(
                "SELECT id,item_name,rarity,value,image_url FROM demo_inventory WHERE client_id=? ORDER BY id DESC LIMIT 1",
                (payload.client_id,)
            ).fetchone()
        else:
            new_item = None
        con.commit()
    except HTTPException:
        con.rollback()
        raise
    except Exception:
        con.rollback()
        raise HTTPException(status_code=500, detail="Не удалось выполнить демо-апгрейд")
    finally:
        con.close()
    return {"ok": True, "won": won, "chance": round(chance, 2), "balance": balance,
            "source": {"id": payload.inventory_id, "name": source["item_name"], "value": source["value"]},
            "target": target, "new_item": dict(new_item) if new_item else None, "demo_mode": True}

@app.post("/api/demo/mines/start")
@app.post("/api/game/mines/start")
async def mines_start(payload: MinesStartRequest, request: Request):
    require_telegram_user(request, payload.client_id)
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        ensure_user(con, payload.client_id)
        active = con.execute(
            "SELECT id FROM demo_mines WHERE client_id=? AND status='active' ORDER BY id DESC LIMIT 1",
            (payload.client_id,)
        ).fetchone()
        if active:
            raise HTTPException(status_code=409, detail="Сначала заверши предыдущий раунд")
        balance = get_user_balance(con, payload.client_id)
        if payload.bet > balance:
            raise HTTPException(status_code=400, detail="Недостаточно G Coin на балансе")
        mine_cells = sorted(secrets.SystemRandom().sample(range(25), payload.mines))
        con.execute("UPDATE demo_users SET balance=balance-? WHERE client_id=?", (payload.bet, payload.client_id))
        cur = con.execute(
            "INSERT INTO demo_mines(client_id,bet,mine_count,mine_cells,opened_cells,multiplier,status) VALUES(?,?,?,?,?,?,?)",
            (payload.client_id, payload.bet, payload.mines, json.dumps(mine_cells), "[]", 1.0, "active")
        )
        con.execute("INSERT INTO balance_transactions(client_id,amount_g,kind,reference,description) VALUES(?,?,?,?,?)",
                    (payload.client_id, -payload.bet, "mines_bet", f"mines_bet_{secrets.token_urlsafe(18)}", f"Ставка в Минёре: {payload.mines} мин"))
        game_id = cur.lastrowid
        balance = get_user_balance(con, payload.client_id)
        con.commit()
    except HTTPException:
        con.rollback()
        raise
    except Exception:
        con.rollback()
        raise HTTPException(status_code=500, detail="Не удалось начать раунд")
    finally:
        con.close()
    return {"ok": True, "game_id": game_id, "balance": balance, "bet": payload.bet,
            "mines": payload.mines, "multiplier": 1.0, "opened": [], "demo_mode": True}

@app.post("/api/demo/mines/reveal")
@app.post("/api/game/mines/reveal")
async def mines_reveal(payload: MinesRevealRequest, request: Request):
    require_telegram_user(request, payload.client_id)
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        game = con.execute(
            "SELECT * FROM demo_mines WHERE id=? AND client_id=?",
            (payload.game_id, payload.client_id)
        ).fetchone()
        if not game:
            raise HTTPException(status_code=404, detail="Раунд не найден")
        if game["status"] != "active":
            raise HTTPException(status_code=409, detail="Раунд уже завершён")
        opened = json.loads(game["opened_cells"])
        if payload.cell in opened:
            raise HTTPException(status_code=409, detail="Эта клетка уже открыта")
        mines = set(json.loads(game["mine_cells"]))
        if payload.cell in mines:
            con.execute("UPDATE demo_mines SET status='lost' WHERE id=?", (payload.game_id,))
            balance = get_user_balance(con, payload.client_id)
            con.commit()
            return {"ok": True, "hit": True, "status": "lost", "opened": opened + [payload.cell],
                    "mine_cells": sorted(mines), "multiplier": float(game["multiplier"]),
                    "balance": balance, "demo_mode": True}
        opened.append(payload.cell)
        safe_count = len(opened)
        mine_count = int(game["mine_count"])
        # Fair combinatorial multiplier with a 97% demo return factor.
        survival_probability = math.comb(25 - mine_count, safe_count) / math.comb(25, safe_count)
        multiplier = round(0.97 / survival_probability, 4)
        con.execute("UPDATE demo_mines SET opened_cells=?,multiplier=? WHERE id=?",
                    (json.dumps(opened), multiplier, payload.game_id))
        balance = get_user_balance(con, payload.client_id)
        con.commit()
        return {"ok": True, "hit": False, "status": "active", "opened": opened,
                "multiplier": multiplier, "balance": balance, "demo_mode": True}
    except HTTPException:
        con.rollback()
        raise
    except Exception:
        con.rollback()
        raise HTTPException(status_code=500, detail="Ошибка обработки клетки")
    finally:
        con.close()

@app.post("/api/demo/mines/cashout")
@app.post("/api/game/mines/cashout")
async def mines_cashout(payload: MinesCashoutRequest, request: Request):
    require_telegram_user(request, payload.client_id)
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        game = con.execute(
            "SELECT * FROM demo_mines WHERE id=? AND client_id=?",
            (payload.game_id, payload.client_id)
        ).fetchone()
        if not game:
            raise HTTPException(status_code=404, detail="Раунд не найден")
        if game["status"] != "active":
            raise HTTPException(status_code=409, detail="Раунд уже завершён")
        if not json.loads(game["opened_cells"]):
            raise HTTPException(status_code=400, detail="Открой хотя бы одну безопасную клетку")
        payout = int(math.floor(int(game["bet"]) * float(game["multiplier"])))
        con.execute("UPDATE demo_users SET balance=balance+? WHERE client_id=?", (payout, payload.client_id))
        con.execute("UPDATE demo_mines SET status='cashed_out' WHERE id=?", (payload.game_id,))
        con.execute("INSERT INTO balance_transactions(client_id,amount_g,kind,reference,description) VALUES(?,?,?,?,?)",
                    (payload.client_id, payout, "mines_payout", f"mines_payout_{payload.game_id}", f"Вывод из Минёра x{float(game['multiplier']):.4f}"))
        balance = get_user_balance(con, payload.client_id)
        con.commit()
    except HTTPException:
        con.rollback()
        raise
    except Exception:
        con.rollback()
        raise HTTPException(status_code=500, detail="Не удалось завершить демо-раунд")
    finally:
        con.close()
    return {"ok": True, "status": "cashed_out", "payout": payout,
            "multiplier": float(game["multiplier"]), "balance": balance, "demo_mode": True}
