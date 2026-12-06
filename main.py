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
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "webapp"
DB_PATH = Path(os.getenv("DB_PATH", str(BASE_DIR / "puhly_gaben.sqlite3")))

app = FastAPI(title="Пухлый Габен Mini App")
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

CASES = {
    "warmup": {"name": "Разогрев", "price": 15},
    "weapon": {"name": "Оружейный", "price": 50},
    "premium": {"name": "Премиум", "price": 100},
    "secret": {"name": "Тайный", "price": 250},
    "dragon": {"name": "Драконий", "price": 500},
    "legend": {"name": "Легенда", "price": 1000},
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
            client_id TEXT PRIMARY KEY, balance INTEGER NOT NULL DEFAULT 100)""")
        con.execute("""CREATE TABLE IF NOT EXISTS demo_inventory (
            id INTEGER PRIMARY KEY AUTOINCREMENT, client_id TEXT NOT NULL,
            item_name TEXT NOT NULL, rarity TEXT NOT NULL, value INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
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

@app.on_event("startup")
def startup():
    init_db()

def validate_client_id(client_id: str):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{12,64}", client_id or ""):
        raise HTTPException(status_code=400, detail="Некорректный demo client id")

def ensure_user(con, client_id: str):
    con.execute("INSERT OR IGNORE INTO demo_users(client_id, balance) VALUES (?, 100)", (client_id,))

def weighted_prize():
    return secrets.SystemRandom().choices(PRIZES, weights=[p["weight"] for p in PRIZES], k=1)[0]

def get_user_balance(con, client_id):
    row = con.execute("SELECT balance FROM demo_users WHERE client_id=?", (client_id,)).fetchone()
    return int(row["balance"])

class OpenCaseRequest(BaseModel):
    client_id: str = Field(min_length=12, max_length=64)
    case_id: str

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

@app.get("/")
async def index():
    return FileResponse(WEB_DIR / "index.html")

@app.get("/api/health")
async def health():
    return {"ok": True, "app": "Пухлый Габен"}

@app.get("/api/config")
async def config():
    return {"app_name": "Пухлый Габен", "currency": "G", "demo_mode": True}

@app.get("/api/steam/search")
async def steam_store_search(q: str = "popular"):
    items = await steam_search(q)
    return {"items": items, "query": q, "country": STEAM_COUNTRY,
            "language": STEAM_LANGUAGE, "mode": "demo_store", "purchasing_enabled": True,
            "currency": "G", "demo_conversion": "1 EUR = 100 G"}

@app.post("/api/demo/steam/purchase")
async def purchase_steam_game(payload: SteamPurchaseRequest):
    validate_client_id(payload.client_id)
    # Always resolve the app and price server-side; never trust a price sent by the browser.
    game = await steam_app_details(payload.app_id)
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        ensure_user(con, payload.client_id)
        already_owned = con.execute(
            "SELECT id FROM demo_owned_games WHERE client_id=? AND app_id=?",
            (payload.client_id, payload.app_id)
        ).fetchone()
        if already_owned:
            raise HTTPException(status_code=409, detail="Эта игра уже есть в твоём демо-инвентаре")
        user = con.execute("SELECT balance FROM demo_users WHERE client_id=?", (payload.client_id,)).fetchone()
        price_g = int(game["price_g"])
        if int(user["balance"]) < price_g:
            raise HTTPException(status_code=400, detail=f"Недостаточно G. Нужно {price_g} G, у тебя {user['balance']} G")
        con.execute("UPDATE demo_users SET balance=balance-? WHERE client_id=?", (price_g, payload.client_id))
        balance_after = get_user_balance(con, payload.client_id)
        con.execute(
            "INSERT INTO demo_owned_games(client_id,app_id,game_name,price_g,steam_price_text,steam_url) VALUES(?,?,?,?,?,?)",
            (payload.client_id, game["app_id"], game["name"], price_g, game["price_text"], game["steam_url"])
        )
        con.execute(
            "INSERT INTO demo_game_purchases(client_id,app_id,game_name,amount_g,balance_after,steam_price_text) VALUES(?,?,?,?,?,?)",
            (payload.client_id, game["app_id"], game["name"], price_g, balance_after, game["price_text"])
        )
        con.commit()
    except HTTPException:
        con.rollback()
        raise
    except sqlite3.IntegrityError:
        con.rollback()
        raise HTTPException(status_code=409, detail="Эта игра уже куплена")
    except Exception as exc:
        con.rollback()
        raise HTTPException(status_code=500, detail="Не удалось оформить демо-покупку") from exc
    finally:
        con.close()
    return {"ok": True, "game": game, "charged_g": price_g, "balance": balance_after,
            "demo_mode": True, "steam_license_delivered": False,
            "message": "Игра добавлена в демо-инвентарь. Лицензия Steam не выдавалась."}

@app.get("/api/demo/state")
async def demo_state(client_id: str):
    validate_client_id(client_id)
    with connect() as con:
        ensure_user(con, client_id)
        user = con.execute("SELECT balance FROM demo_users WHERE client_id=?", (client_id,)).fetchone()
        inventory = con.execute(
            "SELECT id, item_name, rarity, value, created_at FROM demo_inventory WHERE client_id=? ORDER BY id DESC LIMIT 100",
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
    return {"balance": user["balance"], "inventory": [dict(row) for row in inventory],
            "owned_games": [dict(row) for row in owned_games],
            "purchase_history": [dict(row) for row in purchase_history], "demo_mode": True}

@app.post("/api/demo/open-case")
async def demo_open_case(payload: OpenCaseRequest):
    validate_client_id(payload.client_id)
    case = CASES.get(payload.case_id)
    if not case:
        raise HTTPException(status_code=404, detail="Кейс не найден")
    prize = weighted_prize()
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        ensure_user(con, payload.client_id)
        user = con.execute("SELECT balance FROM demo_users WHERE client_id=?", (payload.client_id,)).fetchone()
        if user["balance"] < case["price"]:
            raise HTTPException(status_code=400, detail="Недостаточно демо-баланса")
        con.execute("UPDATE demo_users SET balance=balance-? WHERE client_id=?", (case["price"], payload.client_id))
        con.execute("INSERT INTO demo_inventory(client_id,item_name,rarity,value) VALUES(?,?,?,?)",
                    (payload.client_id, prize["name"], prize["rarity"], prize["value"]))
        con.execute("INSERT INTO demo_openings(client_id,case_id,cost,item_name,item_value) VALUES(?,?,?,?,?)",
                    (payload.client_id, payload.case_id, case["price"], prize["name"], prize["value"]))
        balance = get_user_balance(con, payload.client_id)
        con.commit()
    except HTTPException:
        con.rollback()
        raise
    except Exception:
        con.rollback()
        raise HTTPException(status_code=500, detail="Не удалось открыть демо-кейс")
    finally:
        con.close()
    return {"ok": True, "balance": balance, "case": case["name"], "cost": case["price"],
            "prize": {k: prize[k] for k in ("name", "rarity", "value", "emoji")}, "demo_mode": True}

@app.get("/api/demo/catalog")
async def demo_catalog():
    return {"items": UPGRADE_CATALOG, "demo_mode": True}

@app.post("/api/demo/upgrade")
async def demo_upgrade(payload: UpgradeRequest):
    validate_client_id(payload.client_id)
    target = next((x for x in UPGRADE_CATALOG if x["id"] == payload.target_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="Целевой предмет не найден")
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        ensure_user(con, payload.client_id)
        source = con.execute(
            "SELECT id,item_name,rarity,value FROM demo_inventory WHERE id=? AND client_id=?",
            (payload.inventory_id, payload.client_id)
        ).fetchone()
        if source is None:
            raise HTTPException(status_code=404, detail="Предмет не найден в инвентаре")
        if int(source["value"]) >= int(target["value"]):
            raise HTTPException(status_code=400, detail="Цель должна быть дороже выбранного предмета")
        # Demo chance: source/target ratio with 90% RTP factor, capped at 90%.
        chance = min(90.0, (int(source["value"]) / int(target["value"])) * 90.0)
        won = secrets.SystemRandom().random() * 100 < chance
        con.execute("DELETE FROM demo_inventory WHERE id=? AND client_id=?", (payload.inventory_id, payload.client_id))
        if won:
            con.execute(
                "INSERT INTO demo_inventory(client_id,item_name,rarity,value) VALUES(?,?,?,?)",
                (payload.client_id, target["name"], target["rarity"], target["value"])
            )
        balance = get_user_balance(con, payload.client_id)
        if won:
            new_item = con.execute(
                "SELECT id,item_name,rarity,value FROM demo_inventory WHERE client_id=? ORDER BY id DESC LIMIT 1",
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
async def mines_start(payload: MinesStartRequest):
    validate_client_id(payload.client_id)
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
            raise HTTPException(status_code=400, detail="Недостаточно демо-баланса")
        mine_cells = sorted(secrets.SystemRandom().sample(range(25), payload.mines))
        con.execute("UPDATE demo_users SET balance=balance-? WHERE client_id=?", (payload.bet, payload.client_id))
        cur = con.execute(
            "INSERT INTO demo_mines(client_id,bet,mine_count,mine_cells,opened_cells,multiplier,status) VALUES(?,?,?,?,?,?,?)",
            (payload.client_id, payload.bet, payload.mines, json.dumps(mine_cells), "[]", 1.0, "active")
        )
        game_id = cur.lastrowid
        balance = get_user_balance(con, payload.client_id)
        con.commit()
    except HTTPException:
        con.rollback()
        raise
    except Exception:
        con.rollback()
        raise HTTPException(status_code=500, detail="Не удалось начать демо-раунд")
    finally:
        con.close()
    return {"ok": True, "game_id": game_id, "balance": balance, "bet": payload.bet,
            "mines": payload.mines, "multiplier": 1.0, "opened": [], "demo_mode": True}

@app.post("/api/demo/mines/reveal")
async def mines_reveal(payload: MinesRevealRequest):
    validate_client_id(payload.client_id)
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
async def mines_cashout(payload: MinesCashoutRequest):
    validate_client_id(payload.client_id)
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
